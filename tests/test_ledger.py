import sqlite3
from datetime import datetime, timedelta

import pytest

from onswim.correction import compute_correction
from onswim.ledger import GENESIS, Ledger
from onswim.store import connect, create_site
from onswim.timeutil import KST

T0 = datetime(2027, 7, 20, 9, 0, tzinfo=KST)


@pytest.fixture
def ledger():
    conn = connect(":memory:")
    site = create_site(conn, "테스트 현장", 37.45, 126.70)
    return Ledger(conn), site.id


def test_append_chains_hashes(ledger):
    lg, site_id = ledger
    a = lg.append(site_id, "measurement", T0, {"apparent_temp": 33.0}, recorded_at=T0)
    b = lg.append(site_id, "measurement", T0 + timedelta(hours=2), {"apparent_temp": 34.0}, recorded_at=T0)
    assert (a.seq, b.seq) == (1, 2)
    assert a.prev_hash == GENESIS and b.prev_hash == a.hash
    result = lg.verify(site_id)
    assert result.ok and result.count == 2 and result.last_hash == b.hash


def test_dedupe_key_blocks_duplicates(ledger):
    lg, site_id = ledger
    assert lg.append(site_id, "alert", T0, {"n": 1}, recorded_at=T0, dedupe_key="k") is not None
    assert lg.append(site_id, "alert", T0, {"n": 2}, recorded_at=T0, dedupe_key="k") is None
    assert len(lg.events(site_id)) == 1


def test_rows_cannot_be_changed_or_deleted(ledger):
    lg, site_id = ledger
    lg.append(site_id, "measurement", T0, {"apparent_temp": 33.0}, recorded_at=T0)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        lg.conn.execute("UPDATE events SET payload = '{}'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        lg.conn.execute("DELETE FROM events")


def test_verify_finds_tampering(ledger):
    lg, site_id = ledger
    for i in range(3):
        lg.append(site_id, "measurement", T0 + timedelta(hours=i), {"apparent_temp": 33.0 + i}, recorded_at=T0)
    # 트리거를 우회해 DB 파일을 직접 고친 상황
    lg.conn.execute("DROP TRIGGER events_no_update")
    lg.conn.execute("UPDATE events SET payload = '{\"apparent_temp\":30.0}' WHERE seq = 2")
    result = lg.verify(site_id)
    assert not result.ok and result.broken_seq == 2


def test_events_are_isolated_per_site(ledger):
    lg, site_id = ledger
    other = create_site(lg.conn, "다른 현장", 35.18, 129.07)
    lg.append(site_id, "measurement", T0, {}, recorded_at=T0)
    first_other = lg.append(other.id, "measurement", T0, {}, recorded_at=T0)
    assert first_other.seq == 1 and first_other.prev_hash == GENESIS


def test_correction_uses_prior_then_measurements():
    now = T0
    none = compute_correction("steel", [], now)
    assert none.offset == 3.0 and none.measurements == 0

    one = compute_correction("general", [(now, 4.0)], now)
    assert one.offset == pytest.approx(2.0)  # 사전값 0과 실측 4의 평균

    many = compute_correction("general", [(now - timedelta(hours=h), 3.0) for h in range(0, 10, 2)], now)
    assert 2.4 < many.offset < 3.0  # 실측이 쌓일수록 실측 쪽으로

    old_vs_new = compute_correction("general", [(now - timedelta(days=6), 6.0), (now, 1.0)], now)
    assert old_vs_new.offset < 1.5  # 오래된 실측은 가볍게

    stale = compute_correction("general", [(now - timedelta(days=20), 5.0)], now)
    assert stale.measurements == 0  # 14일 지난 실측은 쓰지 않음
