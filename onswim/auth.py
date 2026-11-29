"""관리자 계정, 세션, 현장 권한.

- 비밀번호: scrypt(표준 라이브러리) + 사용자별 무작위 salt
- 세션: 무작위 토큰을 쿠키로 주고 DB에는 토큰의 SHA-256만 저장
- 권한: admin은 모든 현장, manager는 배정된 현장만
- 로그인 실패: 같은 아이디로 15분 안에 5번 틀리면 15분 잠금
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
import threading
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta

from .timeutil import now_kst, parse_iso

ROLES = {"admin": "관리자", "manager": "안전관리자"}
MIN_PASSWORD_LENGTH = 10

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _DKLEN = 2**14, 8, 1, 32

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    login TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'manager')),
    password_hash TEXT NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS site_members (
    site_id INTEGER NOT NULL REFERENCES sites(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (site_id, user_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    csrf TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""


class AuthError(ValueError):
    pass


@dataclass(frozen=True)
class User:
    id: int
    login: str
    name: str
    role: str
    must_change_password: bool
    active: bool

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def role_label(self) -> str:
        return ROLES[self.role]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "User":
        return cls(
            id=row["id"],
            login=row["login"],
            name=row["name"],
            role=row["role"],
            must_change_password=bool(row["must_change_password"]),
            active=bool(row["active"]),
        )


@dataclass(frozen=True)
class Session:
    token: str  # 쿠키에 넣는 원문. DB에는 해시만 있음
    user: User
    csrf: str
    expires_at: datetime


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# ---------------------------------------------------------------- 비밀번호


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_DKLEN)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest_b64)
        digest = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt_b64), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


# 없는 아이디로 로그인할 때도 같은 시간이 걸리게 하는 더미 해시
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def check_password_policy(password: str, login: str = "") -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"비밀번호는 {MIN_PASSWORD_LENGTH}자 이상이어야 합니다.")
    if login and password.lower() == login.lower():
        raise AuthError("아이디와 같은 비밀번호는 쓸 수 없습니다.")


def temporary_password() -> str:
    return secrets.token_urlsafe(9)  # 12자


# ------------------------------------------------------------------ 사용자


def create_user(
    conn: sqlite3.Connection,
    login: str,
    name: str,
    password: str,
    role: str = "manager",
    must_change_password: bool = True,
) -> User:
    login = login.strip()
    if not login or not name.strip():
        raise AuthError("아이디와 이름을 입력하세요.")
    if role not in ROLES:
        raise AuthError("알 수 없는 역할입니다.")
    check_password_policy(password, login)
    try:
        cur = conn.execute(
            """INSERT INTO users (login, name, role, password_hash, must_change_password, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (login, name.strip(), role, hash_password(password), int(must_change_password), now_kst().isoformat()),
        )
    except sqlite3.IntegrityError:
        raise AuthError("이미 있는 아이디입니다.") from None
    return get_user(conn, cur.lastrowid)


def get_user(conn: sqlite3.Connection, user_id: int) -> User:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise KeyError(f"user {user_id} not found")
    return User.from_row(row)


def list_users(conn: sqlite3.Connection) -> list[User]:
    return [User.from_row(r) for r in conn.execute("SELECT * FROM users ORDER BY role, login")]


def count_users(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def set_password(conn: sqlite3.Connection, user_id: int, password: str, must_change: bool = False) -> None:
    user = get_user(conn, user_id)
    check_password_policy(password, user.login)
    conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
        (hash_password(password), int(must_change), user_id),
    )
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))  # 다른 기기의 세션은 끊음


def change_own_password(conn: sqlite3.Connection, user_id: int, current: str, new: str) -> None:
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not verify_password(current, row["password_hash"]):
        raise AuthError("현재 비밀번호가 맞지 않습니다.")
    if current == new:
        raise AuthError("새 비밀번호가 지금과 같습니다.")
    set_password(conn, user_id, new, must_change=False)


def set_active(conn: sqlite3.Connection, user_id: int, active: bool) -> None:
    conn.execute("UPDATE users SET active = ? WHERE id = ?", (int(active), user_id))
    if not active:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


# ------------------------------------------------------------- 현장 권한


def site_ids_for(conn: sqlite3.Connection, user: User) -> set[int] | None:
    """접근할 수 있는 현장 id. 관리자는 None(전체)."""
    if user.is_admin:
        return None
    return {r[0] for r in conn.execute("SELECT site_id FROM site_members WHERE user_id = ?", (user.id,))}


def can_access_site(conn: sqlite3.Connection, user: User, site_id: int) -> bool:
    if user.is_admin:
        return True
    row = conn.execute(
        "SELECT 1 FROM site_members WHERE user_id = ? AND site_id = ?", (user.id, site_id)
    ).fetchone()
    return row is not None


def add_member(conn: sqlite3.Connection, site_id: int, user_id: int) -> None:
    conn.execute("INSERT OR IGNORE INTO site_members (site_id, user_id) VALUES (?, ?)", (site_id, user_id))


def set_memberships(conn: sqlite3.Connection, user_id: int, site_ids: set[int]) -> None:
    conn.execute("DELETE FROM site_members WHERE user_id = ?", (user_id,))
    for site_id in sorted(site_ids):
        add_member(conn, site_id, user_id)


# ------------------------------------------------------------------ 로그인


class LoginThrottle:
    """같은 아이디의 반복 실패를 막습니다. 프로세스 메모리에만 둡니다."""

    def __init__(self, max_failures: int = 5, window_seconds: float = 900, lock_seconds: float = 900):
        self.max_failures = max_failures
        self.window = window_seconds
        self.lock_seconds = lock_seconds
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def locked(self, login: str, now: float | None = None) -> bool:
        now = _time.monotonic() if now is None else now
        with self._lock:
            return self._locked_until.get(login.lower(), 0) > now

    def fail(self, login: str, now: float | None = None) -> None:
        now = _time.monotonic() if now is None else now
        key = login.lower()
        with self._lock:
            recent = [t for t in self._failures.get(key, []) if now - t < self.window] + [now]
            self._failures[key] = recent
            if len(recent) >= self.max_failures:
                self._locked_until[key] = now + self.lock_seconds
                self._failures[key] = []

    def succeed(self, login: str) -> None:
        with self._lock:
            self._failures.pop(login.lower(), None)
            self._locked_until.pop(login.lower(), None)


def authenticate(conn: sqlite3.Connection, login: str, password: str, throttle: LoginThrottle) -> User:
    login = login.strip()
    if throttle.locked(login):
        raise AuthError("로그인에 여러 번 실패해 잠시 막혔습니다. 15분 뒤 다시 시도하세요.")
    row = conn.execute("SELECT * FROM users WHERE login = ?", (login,)).fetchone()
    ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
    if row is None or not ok or not row["active"]:
        throttle.fail(login)
        raise AuthError("아이디나 비밀번호가 맞지 않습니다.")
    throttle.succeed(login)
    return User.from_row(row)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn: sqlite3.Connection, user: User, hours: float, now: datetime | None = None) -> Session:
    now = now or now_kst()
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    expires = now + timedelta(hours=hours)
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, csrf, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (_token_hash(token), user.id, csrf, now.isoformat(), expires.isoformat()),
    )
    return Session(token=token, user=user, csrf=csrf, expires_at=expires)


def load_session(conn: sqlite3.Connection, token: str | None, now: datetime | None = None) -> Session | None:
    if not token:
        return None
    row = conn.execute(
        """SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token_hash = ?""",
        (_token_hash(token),),
    ).fetchone()
    if row is None:
        return None
    expires = parse_iso(row["expires_at"])
    if expires <= (now or now_kst()) or not row["active"]:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        return None
    return Session(token=token, user=User.from_row(row), csrf=row["csrf"], expires_at=expires)


def delete_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
