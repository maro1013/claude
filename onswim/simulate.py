"""기획서 7장 '폭염경보 날' 시나리오를 데모 기상으로 하루 동안 돌려 봅니다.

근로자 40명 규모 아파트 현장(콘크리트 슬래브)에서 06:50부터 18:10까지 10분마다
엔진을 돌리고, 안전관리자가 2시간마다 측정값을 입력하고, 반장이 휴식 알림에 맞춰
20분씩 쉬는 상황을 흉내 냅니다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, time, timedelta

from .engine import Engine, Policy
from .ledger import Event
from .notify import Notifier, RecordingNotifier
from .rules import RuleSet, load_ruleset
from .store import Site, add_worker, connect, create_site, list_workers
from .timeutil import at_kst
from .weather import DemoProvider

# 안전관리자 측정값이 기상청 값보다 평균 이만큼 높다고 가정 (콘크리트 복사열)
TRUE_SITE_OFFSET = 2.0
MEASURE_TIMES = (time(9, 0), time(11, 0), time(13, 0), time(15, 0))
MEASURE_NOISE = (0.3, -0.2, 0.4, -0.1)


@dataclass
class SimulationResult:
    conn: sqlite3.Connection
    engine: Engine
    site: Site
    day: date
    events: list[Event]


def seed_demo_site(conn: sqlite3.Connection, day: date, name: str = "온쉼 데모 아파트 현장") -> Site:
    site = create_site(
        conn,
        name=name,
        lat=37.4563,
        lon=126.7052,
        address="인천광역시 남동구 (데모)",
        site_type="concrete",
        work_start="07:00",
        work_end="18:00",
    )
    add_worker(conn, site.id, "안전관리자 A", "010-1000-0001", role="manager", birth_year=1985)
    add_worker(conn, site.id, "반장 김", "010-1000-0002", role="foreman", birth_year=1972)
    for i in range(40):
        birth_year = 1975 + (i % 25)  # 28~52세
        if i < 3:
            birth_year = day.year - 62 - i  # 60대 이상 3명
        first_day = day - timedelta(days=2) if i in (3, 4) else day - timedelta(days=60)  # 투입 첫 주 2명
        language = "vi" if 5 <= i < 9 else "ko"  # 베트남어 사용자 4명
        add_worker(
            conn,
            site.id,
            f"근로자{i + 1:02d}",
            f"010-2000-{i + 1:04d}",
            birth_year=birth_year,
            language=language,
            first_day=first_day,
        )
    return site


def run(
    day: date = date(2027, 7, 20),
    db_path: str = ":memory:",
    rules: RuleSet | None = None,
    notifier: Notifier | None = None,
    step_minutes: int = 10,
) -> SimulationResult:
    conn = connect(db_path)
    provider = DemoProvider(t_max=34.0, daily_variation=False)
    engine = Engine(conn, provider, rules or load_ruleset(), notifier or RecordingNotifier(), Policy())
    site = seed_demo_site(conn, day)

    start = at_kst(day, time(6, 50))
    end = at_kst(day, time(18, 10))
    checkin_at = at_kst(day, time(7, 0))
    measure_at = {at_kst(day, t): n for t, n in zip(MEASURE_TIMES, MEASURE_NOISE)}
    manager = "안전관리자 A"
    foreman = "반장 김"

    now = start
    while now <= end:
        if now == checkin_at:
            for worker in list_workers(conn, site.id):
                if worker.role == "worker":
                    engine.check_in(site, worker, now)
        if now in measure_at:
            model = engine.model_apparent_temp(provider.current(site.lat, site.lon, now))
            engine.record_measurement(
                site, now, apparent_temp=round(model + TRUE_SITE_OFFSET + measure_at[now], 1), by=manager
            )

        engine.tick(site, now)

        # 반장: 작업중지 권고 알림을 받으면 현장을 멈추고 확인 기록, 권고가 끝나면 재개 기록
        state = engine.day_state(site, day)
        if state.open_advisory is not None and state.open_stop is None:
            if state.open_rest is not None:
                engine.end_rest(site, now, by=foreman)
            engine.start_stop(site, now, reason=state.open_advisory.payload["reason"], by=foreman)
        elif state.open_advisory is None and state.open_stop is not None:
            engine.end_stop(site, now, by=foreman)

        # 15:20 근로자 한 명이 어지럼을 호소 → 반장이 응급 버튼으로 위급 신호 체크, 16:30 병원 진료로 결과 기록
        if now == at_kst(day, time(15, 20)):
            emergency, _ = engine.record_emergency(site, now, ["dizzy", "nausea"], by=foreman)
        if now == at_kst(day, time(16, 30)):
            engine.record_emergency_outcome(site, now, emergency.seq, "hospital", by=foreman)

        # 반장: 휴식 알림 시각이 지났으면 단체 휴식, 20분 뒤 종료
        state = engine.day_state(site, day)
        timer = engine.timer(state)
        if state.open_rest is not None:
            if now - state.open_rest.occurred_at >= timedelta(minutes=20):
                engine.end_rest(site, now, by=foreman)
        elif timer.active and state.open_stop is None and timer.due is not None and now >= timer.due:
            engine.start_rest(site, now, by=foreman)

        now += timedelta(minutes=step_minutes)

    return SimulationResult(conn, engine, site, day, engine.ledger.events(site.id, work_date=day))


def describe(event: Event) -> str:
    p = event.payload
    t = event.occurred_at.strftime("%H:%M")
    if event.kind == "stage":
        return f"{t} 단계 변경 → {p['name']} (체감 {p['apparent_temp']}℃)"
    if event.kind == "measurement":
        return f"{t} 측정 입력 {p['apparent_temp']}℃ (기상청 기준 {p['model_apparent_temp']}℃, 차이 {p['residual']:+.1f})"
    if event.kind == "rest_start":
        return f"{t} 휴식 시작 ({p['headcount']}명)"
    if event.kind == "rest_end":
        return f"{t} 휴식 종료 ({p['minutes']}분)"
    if event.kind == "stop_advised_start":
        return f"{t} 작업중지 권고 구간 시작: {p['reason']} (자동)"
    if event.kind == "stop_advised_end":
        return f"{t} 작업중지 권고 구간 끝 ({p['minutes']}분)"
    if event.kind == "stop_start":
        return f"{t} 작업중지 확인: {p['reason']} ({p['headcount']}명, {p['by']})"
    if event.kind == "stop_end":
        return f"{t} 작업 재개 ({p['minutes']}분 중지)"
    if event.kind == "emergency":
        return f"{t} 응급 버튼: {p['advice_label']} ({p['by']})"
    if event.kind == "emergency_outcome":
        return f"{t} 응급 결과: {p['label']}"
    if event.kind == "checkin":
        return f"{t} 출역 근로자 #{p['worker_id']}"
    if event.kind == "alert":
        return f"{t} 알림 [{p['alert']}] → 근로자 #{p['worker_id']}"
    return f"{t} {event.kind}"


def summarize(events: list[Event]) -> list[str]:
    """알림은 같은 시각·같은 종류끼리 묶어 한 줄로 보여줍니다."""
    lines: list[str] = []
    alert_groups: dict[tuple[str, str], list[str]] = {}
    order: list[tuple[str, object]] = []
    checkins = 0
    for e in events:
        if e.kind == "checkin":
            checkins += 1
            continue
        if e.kind == "alert":
            key = (e.occurred_at.strftime("%H:%M"), e.payload["alert"])
            if key not in alert_groups:
                alert_groups[key] = []
                order.append(("alert", key))
            alert_groups[key].append(str(e.payload["worker_id"]))
            continue
        order.append(("event", e))
    if checkins:
        lines.append(f"07:00 출역 체크 {checkins}명")
    for kind, item in order:
        if kind == "alert":
            names = alert_groups[item]  # type: ignore[index]
            t, alert = item  # type: ignore[misc]
            lines.append(f"{t} 알림 [{alert}] {len(names)}명")
        else:
            lines.append(describe(item))  # type: ignore[arg-type]
    return lines

