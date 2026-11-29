"""SQLite 저장소: 현장·근로자 기본 정보와 원장 테이블."""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from .grid import latlon_to_grid
from .timeutil import now_kst

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    nx INTEGER NOT NULL,
    ny INTEGER NOT NULL,
    site_type TEXT NOT NULL DEFAULT 'general',
    work_start TEXT NOT NULL DEFAULT '07:00',
    work_end TEXT NOT NULL DEFAULT '18:00',
    checkin_token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workers (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker' CHECK (role IN ('worker', 'foreman', 'manager')),
    birth_year INTEGER,
    language TEXT NOT NULL DEFAULT 'ko',
    first_day TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE (site_id, phone)
);

-- 원장: 측정·휴식·작업중지·알림·출역 기록. 추가만 할 수 있고 고치거나 지울 수 없습니다.
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    work_date TEXT NOT NULL,
    dedupe_key TEXT,
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    UNIQUE (site_id, seq),
    UNIQUE (site_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS events_by_day ON events (site_id, work_date, kind);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    from .auth import ensure_schema

    ensure_schema(conn)
    return conn


@dataclass(frozen=True)
class Site:
    id: int
    name: str
    address: str
    lat: float
    lon: float
    nx: int
    ny: int
    site_type: str
    work_start: time
    work_end: time
    checkin_token: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Site":
        return cls(
            id=row["id"],
            name=row["name"],
            address=row["address"],
            lat=row["lat"],
            lon=row["lon"],
            nx=row["nx"],
            ny=row["ny"],
            site_type=row["site_type"],
            work_start=time.fromisoformat(row["work_start"]),
            work_end=time.fromisoformat(row["work_end"]),
            checkin_token=row["checkin_token"],
        )

    def in_work_hours(self, t: datetime) -> bool:
        return self.work_start <= t.time() < self.work_end


@dataclass(frozen=True)
class Worker:
    id: int
    site_id: int
    name: str
    phone: str
    role: str
    birth_year: int | None
    language: str
    first_day: date | None
    active: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Worker":
        return cls(
            id=row["id"],
            site_id=row["site_id"],
            name=row["name"],
            phone=row["phone"],
            role=row["role"],
            birth_year=row["birth_year"],
            language=row["language"],
            first_day=date.fromisoformat(row["first_day"]) if row["first_day"] else None,
            active=bool(row["active"]),
        )

    def age_on(self, day: date) -> int | None:
        return day.year - self.birth_year if self.birth_year else None


def normalize_phone(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


def mask_phone(phone: str) -> str:
    digits = normalize_phone(phone)
    if len(digits) < 8:
        return "*" * len(digits)
    return f"{digits[:3]}-****-{digits[-4:]}"


def create_site(
    conn: sqlite3.Connection,
    name: str,
    lat: float,
    lon: float,
    address: str = "",
    site_type: str = "general",
    work_start: str = "07:00",
    work_end: str = "18:00",
) -> Site:
    nx, ny = latlon_to_grid(lat, lon)
    time.fromisoformat(work_start), time.fromisoformat(work_end)  # 형식 검사
    cur = conn.execute(
        """INSERT INTO sites (name, address, lat, lon, nx, ny, site_type, work_start, work_end,
                              checkin_token, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            name,
            address,
            lat,
            lon,
            nx,
            ny,
            site_type,
            work_start,
            work_end,
            secrets.token_urlsafe(9),
            now_kst().isoformat(),
        ),
    )
    return get_site(conn, cur.lastrowid)


def get_site(conn: sqlite3.Connection, site_id: int) -> Site:
    row = conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    if row is None:
        raise KeyError(f"site {site_id} not found")
    return Site.from_row(row)


def get_site_by_token(conn: sqlite3.Connection, token: str) -> Site | None:
    row = conn.execute("SELECT * FROM sites WHERE checkin_token = ?", (token,)).fetchone()
    return Site.from_row(row) if row else None


def list_sites(conn: sqlite3.Connection) -> list[Site]:
    return [Site.from_row(r) for r in conn.execute("SELECT * FROM sites ORDER BY id")]


def add_worker(
    conn: sqlite3.Connection,
    site_id: int,
    name: str,
    phone: str,
    role: str = "worker",
    birth_year: int | None = None,
    language: str = "ko",
    first_day: date | None = None,
) -> Worker:
    cur = conn.execute(
        """INSERT INTO workers (site_id, name, phone, role, birth_year, language, first_day, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            site_id,
            name,
            normalize_phone(phone),
            role,
            birth_year,
            language,
            first_day.isoformat() if first_day else None,
            now_kst().isoformat(),
        ),
    )
    return get_worker(conn, cur.lastrowid)


def get_worker(conn: sqlite3.Connection, worker_id: int) -> Worker:
    row = conn.execute("SELECT * FROM workers WHERE id = ?", (worker_id,)).fetchone()
    if row is None:
        raise KeyError(f"worker {worker_id} not found")
    return Worker.from_row(row)


def find_worker_by_phone(conn: sqlite3.Connection, site_id: int, phone: str) -> Worker | None:
    row = conn.execute(
        "SELECT * FROM workers WHERE site_id = ? AND phone = ? AND active = 1",
        (site_id, normalize_phone(phone)),
    ).fetchone()
    return Worker.from_row(row) if row else None


def list_workers(conn: sqlite3.Connection, site_id: int, active_only: bool = True) -> list[Worker]:
    sql = "SELECT * FROM workers WHERE site_id = ?" + (" AND active = 1" if active_only else "")
    return [Worker.from_row(r) for r in conn.execute(sql + " ORDER BY role DESC, id", (site_id,))]


def set_worker_active(conn: sqlite3.Connection, worker_id: int, active: bool) -> None:
    conn.execute("UPDATE workers SET active = ? WHERE id = ?", (1 if active else 0, worker_id))


def purge_worker(conn: sqlite3.Connection, worker_id: int) -> None:
    """근로자 개인정보를 파기합니다. 원장에는 근로자 번호(id)만 있으므로 원장은 그대로 둡니다."""
    conn.execute(
        """UPDATE workers SET name = '파기된 근로자', phone = 'purged-' || id, birth_year = NULL,
                  first_day = NULL, language = 'ko', active = 0 WHERE id = ?""",
        (worker_id,),
    )


def purge_inactive_workers(conn: sqlite3.Connection, site_id: int | None = None) -> int:
    """명단에서 뺀 근로자의 개인정보를 모두 파기하고 건수를 돌려줍니다."""
    sql = "SELECT id FROM workers WHERE active = 0 AND phone NOT LIKE 'purged-%'"
    args: tuple = ()
    if site_id is not None:
        sql += " AND site_id = ?"
        args = (site_id,)
    ids = [r[0] for r in conn.execute(sql, args)]
    for worker_id in ids:
        purge_worker(conn, worker_id)
    return len(ids)


def worker_names(conn: sqlite3.Connection, site_id: int) -> dict[int, str]:
    """화면·리포트 표시용 근로자 이름. 원장에는 이름을 남기지 않고 표시할 때만 찾습니다."""
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM workers WHERE site_id = ?", (site_id,))}
