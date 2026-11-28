"""해시 체인 원장.

각 기록은 앞 기록의 해시를 품고, 기록 시각은 서버가 정합니다. 기록을 고칠 때는
원래 행을 바꾸지 않고 `void`(취소) 기록을 덧붙여 수정 이력을 남깁니다.
행 하나라도 바뀌면 `verify`가 그 위치를 찾아냅니다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable

from .timeutil import KST, parse_iso

GENESIS = "0" * 64


@dataclass(frozen=True)
class Event:
    id: int
    site_id: int
    seq: int
    kind: str
    occurred_at: datetime
    recorded_at: datetime
    work_date: date
    dedupe_key: str | None
    payload: dict
    prev_hash: str
    hash: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Event":
        return cls(
            id=row["id"],
            site_id=row["site_id"],
            seq=row["seq"],
            kind=row["kind"],
            occurred_at=parse_iso(row["occurred_at"]),
            recorded_at=parse_iso(row["recorded_at"]),
            work_date=date.fromisoformat(row["work_date"]),
            dedupe_key=row["dedupe_key"],
            payload=json.loads(row["payload"]),
            prev_hash=row["prev_hash"],
            hash=row["hash"],
        )


@dataclass(frozen=True)
class Verification:
    ok: bool
    count: int
    last_hash: str
    broken_seq: int | None = None


def _canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(
    site_id: int,
    seq: int,
    kind: str,
    occurred_at: str,
    recorded_at: str,
    work_date: str,
    dedupe_key: str | None,
    payload: str,
    prev_hash: str,
) -> str:
    material = "\x1f".join(
        [str(site_id), str(seq), kind, occurred_at, recorded_at, work_date, dedupe_key or "", payload, prev_hash]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class Ledger:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def append(
        self,
        site_id: int,
        kind: str,
        occurred_at: datetime,
        payload: dict,
        recorded_at: datetime,
        dedupe_key: str | None = None,
    ) -> Event | None:
        """기록을 덧붙입니다. 같은 `dedupe_key`가 이미 있으면 아무것도 하지 않고 None."""
        occurred = occurred_at.astimezone(KST)
        occurred_s = occurred.isoformat(timespec="seconds")
        recorded_s = recorded_at.astimezone(KST).isoformat(timespec="seconds")
        work_date = occurred.date().isoformat()
        body = _canonical(payload)
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if dedupe_key is not None:
                exists = conn.execute(
                    "SELECT 1 FROM events WHERE site_id = ? AND dedupe_key = ?", (site_id, dedupe_key)
                ).fetchone()
                if exists:
                    conn.execute("COMMIT")
                    return None
            last = conn.execute(
                "SELECT seq, hash FROM events WHERE site_id = ? ORDER BY seq DESC LIMIT 1", (site_id,)
            ).fetchone()
            seq = (last["seq"] + 1) if last else 1
            prev_hash = last["hash"] if last else GENESIS
            digest = _digest(site_id, seq, kind, occurred_s, recorded_s, work_date, dedupe_key, body, prev_hash)
            cur = conn.execute(
                """INSERT INTO events (site_id, seq, kind, occurred_at, recorded_at, work_date,
                                       dedupe_key, payload, prev_hash, hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (site_id, seq, kind, occurred_s, recorded_s, work_date, dedupe_key, body, prev_hash, digest),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = conn.execute("SELECT * FROM events WHERE id = ?", (cur.lastrowid,)).fetchone()
        return Event.from_row(row)

    def has_key(self, site_id: int, dedupe_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE site_id = ? AND dedupe_key = ?", (site_id, dedupe_key)
        ).fetchone()
        return row is not None

    def events(
        self,
        site_id: int,
        work_date: date | None = None,
        kinds: Iterable[str] | None = None,
        since: date | None = None,
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE site_id = ?"
        args: list = [site_id]
        if work_date is not None:
            sql += " AND work_date = ?"
            args.append(work_date.isoformat())
        if since is not None:
            sql += " AND work_date >= ?"
            args.append(since.isoformat())
        kinds = list(kinds) if kinds is not None else None
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        sql += " ORDER BY seq"
        return [Event.from_row(r) for r in self.conn.execute(sql, args)]

    def get(self, site_id: int, seq: int) -> Event | None:
        row = self.conn.execute("SELECT * FROM events WHERE site_id = ? AND seq = ?", (site_id, seq)).fetchone()
        return Event.from_row(row) if row else None

    def voided_seqs(self, site_id: int) -> dict[int, Event]:
        """취소된 기록 번호 → 취소 기록."""
        return {int(v.payload["target_seq"]): v for v in self.events(site_id, kinds=["void"])}

    def verify(self, site_id: int) -> Verification:
        prev = GENESIS
        count = 0
        for row in self.conn.execute("SELECT * FROM events WHERE site_id = ? ORDER BY seq", (site_id,)):
            count += 1
            expected = _digest(
                row["site_id"],
                row["seq"],
                row["kind"],
                row["occurred_at"],
                row["recorded_at"],
                row["work_date"],
                row["dedupe_key"],
                row["payload"],
                prev,
            )
            if row["prev_hash"] != prev or row["hash"] != expected or row["seq"] != count:
                return Verification(ok=False, count=count, last_hash=prev, broken_seq=row["seq"])
            prev = row["hash"]
        return Verification(ok=True, count=count, last_hash=prev)
