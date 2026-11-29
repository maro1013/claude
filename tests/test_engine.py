from datetime import date, datetime, time, timedelta

import pytest

from onswim.engine import Engine
from onswim.notify import RecordingNotifier
from onswim.report import build_report, render_html, render_pdf, find_korean_font
from onswim.rules import load_ruleset
from onswim.simulate import run, seed_demo_site
from onswim.store import connect, list_workers, purge_inactive_workers, set_worker_active, worker_names
from onswim.timeutil import KST, at_kst
from onswim.weather import DemoProvider

DAY = date(2027, 7, 20)


@pytest.fixture(scope="module")
def sim():
    return run(DAY)


def alerts(events, kind):
    return [e for e in events if e.kind == "alert" and e.payload["alert"] == kind]


def hhmm(events):
    return sorted({e.occurred_at.strftime("%H:%M") for e in events})


def test_scenario_timeline(sim):
    events = sim.events
    stages = [(e.occurred_at.strftime("%H:%M"), e.payload["name"]) for e in events if e.kind == "stage"]
    assert stages == [("08:00", "예방조치"), ("09:50", "휴식 의무"), ("12:20", "오후 작업중지 권고")]

    # 고령 3명 + 투입 첫 주 2명이 휴식 의무 구간 30분 전에 먼저 알림을 받음
    early = alerts(events, "early")
    assert hhmm(early) == ["09:20"] and len(early) == 5

    # 구간 진입 알림: 출역 40명 + 반장 + 안전관리자
    assert len(alerts(events, "rest_band")) == 42

    # 쉼 타이머: 고위험 90분, 일반 120분
    rest_due = alerts(events, "rest_due")
    names = worker_names(sim.conn, sim.site.id)
    assert {e.occurred_at.strftime("%H:%M") for e in rest_due
            if names[e.payload["worker_id"]] in {"근로자01", "근로자04"}} >= {"11:20"}
    assert "11:50" in hhmm(rest_due)
    first_cycle = [e for e in rest_due if e.occurred_at <= at_kst(DAY, time(11, 50))]
    assert len(first_cycle) == 42  # 고위험은 같은 주기에 두 번 받지 않음


def test_stop_advisory_is_separate_from_confirmed_stop(sim):
    # 자동으로는 권고 구간만 기록
    advised = [e for e in sim.events if e.kind == "stop_advised_start"]
    advised_end = [e for e in sim.events if e.kind == "stop_advised_end"]
    assert hhmm(advised) == ["14:00"] and hhmm(advised_end) == ["17:00"] and advised_end[0].payload["minutes"] == 180
    assert len(alerts(sim.events, "stop")) == 42
    assert "권고 구간" in alerts(sim.events, "stop")[0].payload["message"]
    # 실제 중지는 반장이 확인한 기록만
    starts = [e for e in sim.events if e.kind == "stop_start"]
    assert hhmm(starts) == ["14:00"] and starts[0].payload["by"] == "반장 김" and starts[0].payload["headcount"] == 40


def test_advisory_without_confirmation_is_flagged():
    conn = connect(":memory:")
    engine = Engine(conn, DemoProvider(daily_variation=False, t_max=36.0), load_ruleset(), RecordingNotifier())
    site = seed_demo_site(conn, DAY)
    for minutes in range(0, 660, 10):
        engine.tick(site, at_kst(DAY, time(7)) + timedelta(minutes=minutes))
    assert not [e for e in engine.ledger.events(site.id) if e.kind == "stop_start"]  # 자동으로 만들지 않음
    report = build_report(engine, site, DAY, now=at_kst(DAY, time(18, 30)))
    assert report.advisories and report.stops == []
    assert [g.title for g in report.stop_gaps] == ["작업중지 권고 구간에 중지 확인 없음"]


def test_ledger_has_no_names_or_phones(sim):
    import json

    raw = " ".join(json.dumps(e.payload, ensure_ascii=False) for e in sim.events)
    assert "근로자01" not in raw and "010" not in raw and "안전관리자 A" in raw  # 기록자 이름만 남음


def test_ledger_is_consistent(sim):
    assert sim.engine.ledger.verify(sim.site.id).ok


def test_tick_is_idempotent(sim):
    again = sim.engine.tick(sim.site, at_kst(DAY, time(12, 0)))
    assert [e for e in again if e.kind == "alert"] == []


def test_measurements_update_correction(sim):
    correction = sim.engine.correction(sim.site, at_kst(DAY, time(18, 0)))
    assert correction.measurements == 4
    assert 1.8 <= correction.offset <= 2.2  # 실측 평균 차이 +2.1, 사전값 +1.5


def test_report_summary(sim):
    report = build_report(sim.engine, sim.site, DAY, now=at_kst(DAY, time(18, 30)))
    assert report.checkins == 40 and report.elderly == 3 and report.first_week == 2
    assert len(report.valid_measurements) == 4
    assert [(r.start.strftime("%H:%M"), r.minutes, r.detail) for r in report.rests] == [("11:50", 20, "충족")]
    assert report.stop_minutes == 180
    assert report.rest_gaps == []
    # 15시 측정 뒤 18시까지 측정이 없음 → 확인 필요
    assert [(g.start.strftime("%H:%M"), g.end.strftime("%H:%M")) for g in report.measure_gaps] == [("15:00", "18:00")]
    assert report.verification.ok
    html = render_html(report)
    assert "측정 간격 2시간 초과" in html and "오후 작업중지 권고" in html


@pytest.mark.skipif(find_korean_font() is None, reason="한글 글꼴 없음")
def test_report_pdf(sim):
    pdf = render_pdf(build_report(sim.engine, sim.site, DAY, now=at_kst(DAY, time(18, 30))))
    assert pdf.startswith(b"%PDF") and len(pdf) > 5000


@pytest.fixture
def fresh():
    conn = connect(":memory:")
    engine = Engine(conn, DemoProvider(daily_variation=False), load_ruleset(), RecordingNotifier())
    site = seed_demo_site(conn, DAY)
    return engine, site


def test_void_keeps_history_and_drops_from_correction(fresh):
    engine, site = fresh
    now = at_kst(DAY, time(11))
    m = engine.record_measurement(site, now, apparent_temp=45.0, by="A")
    assert engine.correction(site, now).measurements == 1
    engine.void(site, now + timedelta(minutes=1), m.seq, "단위 오입력")
    assert engine.correction(site, now).measurements == 0
    with pytest.raises(ValueError, match="이미 취소"):
        engine.void(site, now, m.seq, "다시")
    report = build_report(engine, site, DAY, now=now + timedelta(minutes=2))
    assert report.measurements[0].void is not None and report.valid_measurements == []
    assert engine.ledger.verify(site.id).ok


def test_measurement_from_temp_and_humidity(fresh):
    engine, site = fresh
    e = engine.record_measurement(site, at_kst(DAY, time(11)), temp=33.0, humidity=60.0)
    assert e.payload["apparent_temp"] == pytest.approx(33.5, abs=0.1)
    with pytest.raises(ValueError):
        engine.record_measurement(site, at_kst(DAY, time(11)))
    with pytest.raises(ValueError):
        engine.record_measurement(site, at_kst(DAY, time(11)), apparent_temp=99)


def test_short_rest_is_flagged(fresh):
    engine, site = fresh
    start = at_kst(DAY, time(10))
    engine.start_rest(site, start)
    with pytest.raises(ValueError):
        engine.start_rest(site, start)
    end = engine.end_rest(site, start + timedelta(minutes=12))
    assert end.payload["minutes"] == 12 and end.payload["sufficient"] is False


def test_only_checked_in_workers_get_alerts(fresh):
    engine, site = fresh
    notifier = engine.notifier
    worker = next(w for w in list_workers(engine.conn, site.id) if w.role == "worker")
    engine.check_in(site, worker, at_kst(DAY, time(7)))
    assert engine.check_in(site, worker, at_kst(DAY, time(7, 5))) is None  # 하루 한 번
    for minutes in range(0, 600, 10):
        engine.tick(site, at_kst(DAY, time(7)) + timedelta(minutes=minutes))
    phones = {m.to for m in notifier.sent}
    leads = {w.phone for w in list_workers(engine.conn, site.id) if w.role != "worker"}
    assert phones == leads | {worker.phone}


def test_no_ticks_outside_work_hours(fresh):
    engine, site = fresh
    assert engine.tick(site, datetime(2027, 7, 20, 5, 0, tzinfo=KST)) == []
    assert engine.tick(site, datetime(2027, 7, 20, 19, 0, tzinfo=KST)) == []


def test_purge_worker_keeps_ledger_valid():
    sim = run(DAY)  # 근로자를 파기하므로 공용 시뮬레이션을 쓰지 않음
    worker = next(w for w in list_workers(sim.conn, sim.site.id) if w.name == "근로자01")
    set_worker_active(sim.conn, worker.id, False)
    assert purge_inactive_workers(sim.conn, sim.site.id) == 1
    assert worker_names(sim.conn, sim.site.id)[worker.id] == "파기된 근로자"
    assert sim.engine.ledger.verify(sim.site.id).ok  # 원장은 손대지 않음
    report = build_report(sim.engine, sim.site, DAY, now=at_kst(DAY, time(18, 30)))
    assert report.checkins == 40
