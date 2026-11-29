"""현장 판정·알림 엔진.

`assess`는 읽기만 하고, `tick`은 주기적으로(기본 10분) 돌면서 단계 변화를 기록하고
알림을 보내고 작업중지를 자동 기록합니다. 관리자 입력(측정·휴식·작업중지·취소)도 여기서
원장에 남깁니다.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .correction import Correction, compute_correction
from .emergency import OUTCOMES, Triage, triage
from .ledger import Event, Ledger
from .notify import LogNotifier, Notifier, OutgoingMessage, SendResult, render
from .rules import DayPlan, Requirement, RuleSet, estimate_crossing, plan_day
from .store import Site, Worker, get_worker, list_workers
from .thermal import apparent_temp_summer, estimate_wbgt
from .timeutil import KST, at_kst
from .weather import WeatherPoint, WeatherProvider

LEAD_ROLES = ("foreman", "manager")
MAX_SEND_ATTEMPTS = 3  # 발송 실패 시 다음 판정 때 다시 시도하는 최대 횟수


@dataclass(frozen=True)
class Policy:
    high_risk_age: int = 60
    first_week_days: int = 7
    early_alert_minutes: int = 30
    high_risk_rest_every_minutes: int = 90
    measure_every_minutes: int = 120


@dataclass(frozen=True)
class WorkerRisk:
    worker: Worker
    age: int | None
    elderly: bool
    first_week: bool

    @property
    def high_risk(self) -> bool:
        return self.elderly or self.first_week


@dataclass(frozen=True)
class HourPoint:
    time: datetime
    temp: float
    humidity: float
    model_apparent_temp: float
    apparent_temp: float
    wbgt: float
    level: int


@dataclass(frozen=True)
class RestTimer:
    active: bool
    cycle_start: datetime | None = None
    due: datetime | None = None
    due_high_risk: datetime | None = None
    resting_since: datetime | None = None


@dataclass
class DayState:
    level: int = 0
    band_entry: datetime | None = None
    last_rest_end: datetime | None = None
    open_rest: Event | None = None
    open_stop: Event | None = None
    last_stop_end: datetime | None = None
    open_advisory: Event | None = None  # 작업중지 권고 구간 (자동 기록, 실제 중지는 아님)
    measurements: list[Event] = field(default_factory=list)
    checked_in: list[int] = field(default_factory=list)

    @property
    def last_measurement(self) -> Event | None:
        return self.measurements[-1] if self.measurements else None


@dataclass(frozen=True)
class SiteStatus:
    site: Site
    now: datetime
    observed: WeatherPoint
    model_apparent_temp: float
    correction: Correction
    apparent_temp: float
    wbgt: float
    requirement: Requirement
    hourly: list[HourPoint]
    today: DayPlan
    tomorrow: DayPlan
    timer: RestTimer
    state: DayState
    present: list[WorkerRisk]
    in_work_hours: bool
    in_season: bool


class Engine:
    def __init__(
        self,
        conn: sqlite3.Connection,
        provider: WeatherProvider,
        rules: RuleSet,
        notifier: Notifier | None = None,
        policy: Policy | None = None,
    ):
        self.conn = conn
        self.ledger = Ledger(conn)
        self.provider = provider
        self.rules = rules
        self.notifier = notifier or LogNotifier()
        self.policy = policy or Policy()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 읽기

    def correction(self, site: Site, now: datetime) -> Correction:
        voided = self.ledger.voided_seqs(site.id)
        since = (now - timedelta(days=14)).date()
        residuals = [
            (e.occurred_at, float(e.payload["residual"]))
            for e in self.ledger.events(site.id, kinds=["measurement"], since=since)
            if e.seq not in voided
        ]
        return compute_correction(site.site_type, residuals, now)

    def risk(self, worker: Worker, day: date) -> WorkerRisk:
        age = worker.age_on(day)
        elderly = age is not None and age >= self.policy.high_risk_age
        first_week = (
            worker.first_day is not None and 0 <= (day - worker.first_day).days < self.policy.first_week_days
        )
        return WorkerRisk(worker=worker, age=age, elderly=elderly, first_week=first_week)

    def day_state(self, site: Site, day: date) -> DayState:
        voided = self.ledger.voided_seqs(site.id)
        state = DayState()
        rest_from = self.rules.rest_from_level
        for e in self.ledger.events(site.id, work_date=day):
            if e.seq in voided or e.kind == "void":
                continue
            if e.kind == "stage":
                before, after = int(e.payload["from_level"]), int(e.payload["to_level"])
                state.level = after
                if before < rest_from <= after:
                    state.band_entry = e.occurred_at
                elif after < rest_from:
                    state.band_entry = None
            elif e.kind == "rest_start":
                state.open_rest = e
            elif e.kind == "rest_end" and state.open_rest is not None:
                state.open_rest = None
                state.last_rest_end = e.occurred_at
            elif e.kind == "stop_start":
                state.open_stop = e
            elif e.kind == "stop_end" and state.open_stop is not None:
                state.open_stop = None
                state.last_stop_end = e.occurred_at
            elif e.kind == "stop_advised_start":
                state.open_advisory = e
            elif e.kind == "stop_advised_end":
                state.open_advisory = None
            elif e.kind == "measurement":
                state.measurements.append(e)
            elif e.kind == "checkin":
                state.checked_in.append(int(e.payload["worker_id"]))
        return state

    def present(self, site: Site, day: date, state: DayState | None = None) -> list[WorkerRisk]:
        state = state or self.day_state(site, day)
        result = []
        for worker_id in dict.fromkeys(state.checked_in):
            worker = get_worker(self.conn, worker_id)
            if worker.active:
                result.append(self.risk(worker, day))
        return result

    def leads(self, site: Site) -> list[Worker]:
        return [w for w in list_workers(self.conn, site.id) if w.role in LEAD_ROLES]

    def model_apparent_temp(self, point: WeatherPoint) -> float:
        return apparent_temp_summer(point.temp, point.humidity)

    def timer(self, state: DayState) -> RestTimer:
        if state.level < self.rules.rest_from_level or state.band_entry is None:
            return RestTimer(active=False)
        starts = [state.band_entry]
        for t in (state.last_rest_end, state.last_stop_end):
            if t is not None and t >= state.band_entry:
                starts.append(t)
        cycle_start = max(starts)
        return RestTimer(
            active=True,
            cycle_start=cycle_start,
            due=cycle_start + timedelta(minutes=self.rules.rest_every_minutes),
            due_high_risk=cycle_start + timedelta(minutes=self.policy.high_risk_rest_every_minutes),
            resting_since=state.open_rest.occurred_at if state.open_rest else None,
        )

    def assess(self, site: Site, now: datetime) -> SiteStatus:
        now = now.astimezone(KST)
        correction = self.correction(site, now)
        observed = self.provider.current(site.lat, site.lon, now)
        model_at = self.model_apparent_temp(observed)
        site_at = model_at + correction.offset

        hourly = []
        for p in self.provider.hourly(site.lat, site.lon, now):
            m = self.model_apparent_temp(p)
            corrected = m + correction.offset
            hourly.append(
                HourPoint(
                    time=p.time,
                    temp=p.temp,
                    humidity=p.humidity,
                    model_apparent_temp=m,
                    apparent_temp=corrected,
                    wbgt=estimate_wbgt(p.temp, p.humidity),
                    level=self.rules.stage_for(corrected).level,
                )
            )
        series = [(h.time, h.apparent_temp) for h in hourly]
        today = plan_day(series, now.date(), site.work_start, site.work_end, self.rules)
        tomorrow = plan_day(series, now.date() + timedelta(days=1), site.work_start, site.work_end, self.rules)
        state = self.day_state(site, now.date())
        return SiteStatus(
            site=site,
            now=now,
            observed=observed,
            model_apparent_temp=model_at,
            correction=correction,
            apparent_temp=site_at,
            wbgt=estimate_wbgt(observed.temp, observed.humidity),
            requirement=self.rules.requirement(site_at, now),
            hourly=hourly,
            today=today,
            tomorrow=tomorrow,
            timer=self.timer(state),
            state=state,
            present=self.present(site, now.date(), state),
            in_work_hours=site.in_work_hours(now),
            in_season=self.rules.in_season(now.date()),
        )

    # ------------------------------------------------------------ 관리자 입력

    def check_in(self, site: Site, worker: Worker, now: datetime) -> Event | None:
        risk = self.risk(worker, now.date())
        return self.ledger.append(
            site.id,
            "checkin",
            now,
            {"worker_id": worker.id, "elderly": risk.elderly, "first_week": risk.first_week},
            recorded_at=now,
            dedupe_key=f"checkin:{now.date().isoformat()}:{worker.id}",
        )

    def record_measurement(
        self,
        site: Site,
        now: datetime,
        apparent_temp: float | None = None,
        temp: float | None = None,
        humidity: float | None = None,
        occurred_at: datetime | None = None,
        by: str = "",
        note: str = "",
    ) -> Event:
        occurred = (occurred_at or now).astimezone(KST)
        if occurred > now + timedelta(minutes=5):
            raise ValueError("미래 시각의 측정값은 기록할 수 없습니다.")
        if apparent_temp is None:
            if temp is None or humidity is None:
                raise ValueError("체감온도, 또는 기온과 습도를 입력하세요.")
            apparent_temp = apparent_temp_summer(temp, humidity)
        if not -30.0 <= apparent_temp <= 60.0:
            raise ValueError("체감온도 값이 범위를 벗어났습니다.")
        observed = self.provider.current(site.lat, site.lon, occurred)
        model_at = self.model_apparent_temp(observed)
        before = self.correction(site, occurred)
        payload = {
            "apparent_temp": round(apparent_temp, 1),
            "temp": temp,
            "humidity": humidity,
            "model_apparent_temp": round(model_at, 2),
            "offset_before": before.offset,
            "residual": round(apparent_temp - model_at, 2),
            "by": by,
            "note": note,
        }
        event = self.ledger.append(site.id, "measurement", occurred, payload, recorded_at=now)
        assert event is not None
        return event

    def start_rest(self, site: Site, now: datetime, by: str = "") -> Event:
        state = self.day_state(site, now.date())
        if state.open_rest is not None:
            raise ValueError("이미 휴식 중입니다.")
        present = self.present(site, now.date(), state)
        event = self.ledger.append(
            site.id, "rest_start", now, {"by": by, "headcount": len(present)}, recorded_at=now
        )
        assert event is not None
        return event

    def end_rest(self, site: Site, now: datetime, by: str = "") -> Event:
        state = self.day_state(site, now.date())
        if state.open_rest is None:
            raise ValueError("진행 중인 휴식이 없습니다.")
        minutes = round((now - state.open_rest.occurred_at).total_seconds() / 60)
        event = self.ledger.append(
            site.id,
            "rest_end",
            now,
            {
                "by": by,
                "start_seq": state.open_rest.seq,
                "minutes": minutes,
                "sufficient": minutes >= self.rules.rest_min_minutes,
            },
            recorded_at=now,
        )
        assert event is not None
        return event

    def start_stop(self, site: Site, now: datetime, reason: str, by: str = "") -> Event:
        """현장이 실제로 작업을 멈췄다고 사람이 확인한 기록. 자동으로는 만들지 않습니다."""
        state = self.day_state(site, now.date())
        if state.open_stop is not None:
            raise ValueError("이미 작업중지 중입니다.")
        present = self.present(site, now.date(), state)
        event = self.ledger.append(
            site.id, "stop_start", now, {"reason": reason, "by": by, "headcount": len(present)}, recorded_at=now
        )
        assert event is not None
        return event

    def end_stop(self, site: Site, now: datetime, by: str = "") -> Event:
        state = self.day_state(site, now.date())
        if state.open_stop is None:
            raise ValueError("진행 중인 작업중지가 없습니다.")
        minutes = round((now - state.open_stop.occurred_at).total_seconds() / 60)
        event = self.ledger.append(
            site.id, "stop_end", now, {"by": by, "start_seq": state.open_stop.seq, "minutes": minutes}, recorded_at=now
        )
        assert event is not None
        return event

    def _start_advisory(self, site: Site, now: datetime, reason: str) -> Event | None:
        """지침상 작업중지 권고 구간에 들어갔다는 기록. 현장이 멈췄다는 뜻이 아닙니다."""
        return self.ledger.append(
            site.id,
            "stop_advised_start",
            now,
            {"reason": reason},
            recorded_at=now,
            dedupe_key=f"stop_advice:{now.date().isoformat()}:{reason}",
        )

    def _end_advisory(self, site: Site, now: datetime, start: Event, occurred_at: datetime | None = None) -> Event:
        occurred = occurred_at or now
        event = self.ledger.append(
            site.id,
            "stop_advised_end",
            occurred,
            {"start_seq": start.seq, "minutes": round((occurred - start.occurred_at).total_seconds() / 60)},
            recorded_at=now,
        )
        assert event is not None
        return event

    def void(self, site: Site, now: datetime, seq: int, reason: str, by: str = "") -> Event:
        target = self.ledger.get(site.id, seq)
        if target is None:
            raise ValueError(f"{seq}번 기록이 없습니다.")
        if target.kind not in ("measurement", "rest_start", "rest_end", "stop_start", "stop_end", "checkin", "emergency"):
            raise ValueError("이 기록은 취소할 수 없습니다.")
        if not reason.strip():
            raise ValueError("취소 사유를 입력하세요.")
        event = self.ledger.append(
            site.id,
            "void",
            now,
            {"target_seq": seq, "target_kind": target.kind, "reason": reason.strip(), "by": by},
            recorded_at=now,
            dedupe_key=f"void:{seq}",
        )
        if event is None:
            raise ValueError("이미 취소된 기록입니다.")
        return event

    def send_test(self, site: Site, worker: Worker, now: datetime) -> Event | None:
        """번호 확인용 테스트 메시지. 매번 새로 보냅니다."""
        written = self._alert(site, now, [worker], "test", f"test:{uuid.uuid4().hex}", {})
        return written[0] if written else None

    def record_emergency(self, site: Site, now: datetime, symptoms: list[str], by: str = "") -> tuple[Event, Triage]:
        """응급 버튼 사용을 기록하고 반장·안전관리자에게 바로 알립니다.

        건강정보(민감정보)를 남기지 않으려고 증상과 근로자 이름은 저장하지 않고,
        위급 신호가 있었는지(119 안내 여부)와 시각·기록자만 남깁니다.
        """
        result = triage(symptoms)
        event = self.ledger.append(
            site.id,
            "emergency",
            now,
            {"advice": result.level, "advice_label": result.label, "by": by.strip()},
            recorded_at=now,
        )
        assert event is not None
        values = {"시각": f"{now:%H:%M}", "안내": result.label, "기록자": by.strip() or "미입력"}
        self._alert(site, now, self.leads(site), "emergency", f"emergency:{event.seq}", values)
        return event, result

    def record_emergency_outcome(
        self, site: Site, now: datetime, seq: int, outcome: str, by: str = ""
    ) -> Event:
        target = self.ledger.get(site.id, seq)
        if target is None or target.kind != "emergency":
            raise ValueError(f"{seq}번 응급 기록이 없습니다.")
        if outcome not in OUTCOMES:
            raise ValueError("결과를 고르세요.")
        event = self.ledger.append(
            site.id,
            "emergency_outcome",
            now,
            {"target_seq": seq, "outcome": outcome, "label": OUTCOMES[outcome], "by": by.strip()},
            recorded_at=now,
            dedupe_key=f"emergency_outcome:{seq}",
        )
        if event is None:
            raise ValueError("이미 결과를 기록했습니다.")
        return event

    # --------------------------------------------------------------- 주기 실행

    def tick(self, site: Site, now: datetime) -> list[Event]:
        with self._lock:
            return self._tick(site, now.astimezone(KST))

    def _tick(self, site: Site, now: datetime) -> list[Event]:
        written: list[Event] = self._retry_failed(site, now)
        day = now.date()

        if not site.in_work_hours(now):
            state = self.day_state(site, day)
            work_end = at_kst(day, site.work_end)
            if state.open_advisory is not None and now >= work_end:
                written.append(self._end_advisory(site, now, state.open_advisory, occurred_at=work_end))
            return written

        status = self.assess(site, now)
        state = status.state
        level = status.requirement.stage.level
        rest_from = self.rules.rest_from_level
        values = {"체감": f"{status.apparent_temp:.0f}"}
        everyone = self._everyone(site, status.present)
        leads = self.leads(site)

        # 1) 단계 변화
        if level != state.level:
            stage_event = self.ledger.append(
                site.id,
                "stage",
                now,
                {
                    "from_level": state.level,
                    "to_level": level,
                    "name": status.requirement.stage.name,
                    "apparent_temp": round(status.apparent_temp, 1),
                },
                recorded_at=now,
            )
            assert stage_event is not None
            written.append(stage_event)
            if state.level < rest_from <= level:
                written += self._alert(site, now, everyone, "rest_band", f"rest_band:{stage_event.seq}", values)
            elif state.level < 1 <= level:
                written += self._alert(site, now, leads, "caution", f"caution:{day}", values)
            if state.level >= rest_from > level:
                written += self._alert(site, now, leads, "band_exit", f"band_exit:{stage_event.seq}", values)
            state = self.day_state(site, day)

        # 2) 고위험 근로자 조기 알림
        if level < rest_from:
            threshold = self.rules.threshold(rest_from)
            series = [(h.time, h.apparent_temp) for h in status.hourly]
            crossing = estimate_crossing(
                series, threshold, now, timedelta(minutes=self.policy.early_alert_minutes)
            )
            if crossing is not None:
                high_risk = [r.worker for r in status.present if r.high_risk]
                minutes = max(1, round((crossing - now).total_seconds() / 60))
                written += self._alert(
                    site, now, high_risk, "early", f"early:{day}", {"분": str(minutes), "기준": f"{threshold:g}"}
                )

        # 3) 작업중지 권고 구간 (실제 중지는 반장이 확인해 따로 기록)
        req = status.requirement
        if req.stop_required and state.open_advisory is None:
            advice = self._start_advisory(site, now, req.stop_reason or "")
            if advice is not None:
                written.append(advice)
                written += self._alert(
                    site, now, everyone, "stop", f"stop:{advice.seq}", {"사유": req.stop_reason or ""}
                )
        elif not req.stop_required and state.open_advisory is not None:
            end_event = self._end_advisory(site, now, state.open_advisory)
            written.append(end_event)
            written += self._alert(site, now, everyone, "stop_end", f"stop_end:{end_event.seq}", {})
        state = self.day_state(site, day)

        # 4) 쉼 타이머
        timer = self.timer(state)
        if timer.active and state.open_stop is None and state.open_rest is None:
            key = f"rest_due:{timer.cycle_start.isoformat()}"
            if timer.due_high_risk is not None and now >= timer.due_high_risk:
                high_risk = [r.worker for r in status.present if r.high_risk]
                written += self._alert(site, now, high_risk, "rest_due", key, values)
            if timer.due is not None and now >= timer.due:
                written += self._alert(site, now, everyone, "rest_due", key, values)

        # 5) 측정 독려 (관리자)
        if level >= 1:
            last = state.last_measurement
            if last is None:
                key = f"measure_due:{day}:first"
            elif now - last.occurred_at >= timedelta(minutes=self.policy.measure_every_minutes):
                key = f"measure_due:{last.seq}"
            else:
                key = None
            if key is not None:
                managers = [w for w in leads if w.role == "manager"] or leads
                written += self._alert(site, now, managers, "measure_due", key, {})

        return written

    def _everyone(self, site: Site, present: list[WorkerRisk]) -> list[Worker]:
        people = {w.id: w for w in self.leads(site)}
        for r in present:
            people.setdefault(r.worker.id, r.worker)
        return list(people.values())

    def _alert(
        self, site: Site, now: datetime, recipients: list[Worker], kind: str, key: str, values: dict[str, str]
    ) -> list[Event]:
        """수신자별로 한 번씩만 보냅니다. 실패한 건은 다음 판정 때 최대 3번까지 다시 보냅니다."""
        pending: list[tuple[Worker, str, int, OutgoingMessage]] = []
        for worker in recipients:
            dedupe = f"{key}:{worker.id}"
            # 이미 보냈거나 실패해 재시도 대기 중이면 건너뜀 (재시도는 _retry_failed가 맡음)
            if self.ledger.has_key(site.id, dedupe) or self.ledger.has_key(site.id, f"{dedupe}:fail1"):
                continue
            variables = {"현장": site.name, **values}
            text = render(kind, variables, worker.language)
            pending.append((worker, dedupe, 1, OutgoingMessage(worker.phone, text, kind, variables)))
        return self._send(site, now, pending)

    def _send(
        self, site: Site, now: datetime, pending: list[tuple[Worker, str, int, OutgoingMessage]]
    ) -> list[Event]:
        if not pending:
            return []
        try:
            results = self.notifier.send_many([m for *_, m in pending])
        except Exception as exc:  # 발송기 오류로 판정이 멈추지 않게 합니다
            results = [SendResult(ok=False, channel=self.notifier.channel, error=str(exc)) for _ in pending]

        written: list[Event] = []
        for (worker, dedupe, attempt, message), result in zip(pending, results):
            event = self.ledger.append(
                site.id,
                "alert",
                now,
                {
                    "alert": message.kind,
                    "worker_id": worker.id,
                    "role": worker.role,
                    "channel": result.channel,
                    "ok": result.ok,
                    "error": result.error,
                    "message_id": result.message_id,
                    "message": message.text,
                    "variables": message.variables,
                    "attempt": attempt,
                },
                recorded_at=now,
                dedupe_key=dedupe if result.ok else f"{dedupe}:fail{attempt}",
            )
            if event is not None:
                written.append(event)
        return written

    def _retry_failed(self, site: Site, now: datetime) -> list[Event]:
        """오늘 실패한 알림을 다시 보냅니다. 한 건당 최대 MAX_SEND_ATTEMPTS번, 판정 주기마다 한 번."""
        latest: dict[str, Event] = {}
        for e in self.ledger.events(site.id, work_date=now.date(), kinds=["alert"]):
            if e.payload.get("ok") or not e.dedupe_key or ":fail" not in e.dedupe_key:
                continue
            base = e.dedupe_key.rsplit(":fail", 1)[0]
            latest[base] = e  # seq 순이므로 마지막이 최신 시도
        pending: list[tuple[Worker, str, int, OutgoingMessage]] = []
        for base, e in latest.items():
            attempt = int(e.payload.get("attempt", 1))
            if (
                e.payload.get("alert") == "test"
                or attempt >= MAX_SEND_ATTEMPTS
                or e.occurred_at >= now
                or self.ledger.has_key(site.id, base)
            ):
                continue
            try:
                worker = get_worker(self.conn, int(e.payload["worker_id"]))
            except KeyError:
                continue
            if not worker.active:
                continue
            message = OutgoingMessage(worker.phone, e.payload["message"], e.payload["alert"],
                                      dict(e.payload.get("variables") or {}))
            pending.append((worker, base, attempt + 1, message))
        return self._send(site, now, pending)
