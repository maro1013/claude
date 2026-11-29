"""자동 증빙 리포트: 하루치 측정·휴식·작업중지·알림 기록과 이행 점검 결과."""

from __future__ import annotations

import io
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .correction import site_type_label
from .engine import Engine
from .ledger import Event, Verification
from .store import Site, worker_names
from .timeutil import KST, at_kst

ALERT_LABELS = {
    "caution": "예방조치 안내",
    "early": "고위험 근로자 조기 알림",
    "rest_band": "휴식 의무 구간 진입",
    "rest_due": "휴식 알림",
    "stop": "작업중지 알림",
    "stop_end": "작업중지 종료 안내",
    "band_exit": "휴식 의무 구간 해제",
    "measure_due": "측정 독려",
}

LANGUAGE_LABELS = {"ko": "한국어", "vi": "베트남어", "zh": "중국어", "th": "태국어", "uz": "우즈베크어",
                   "km": "크메르어", "ne": "네팔어", "id": "인도네시아어", "en": "영어", "mn": "몽골어"}

TEMPLATE_DIR = Path(__file__).parent / "web" / "templates"


@dataclass(frozen=True)
class MeasurementRow:
    seq: int
    time: datetime
    apparent_temp: float
    model_apparent_temp: float
    residual: float
    by: str
    note: str
    void: Event | None


@dataclass(frozen=True)
class SpanRow:
    start_seq: int
    start: datetime
    end: datetime | None
    minutes: int | None
    headcount: int
    by: str
    detail: str  # 휴식: 충족 여부 / 작업중지: 사유
    flag: bool  # 휴식 20분 미만, 작업중지 진행 중 등 확인이 필요한 행


@dataclass(frozen=True)
class AlertRow:
    time: datetime
    kind: str
    label: str
    count: int
    failed: int
    sample: str


@dataclass(frozen=True)
class EmergencyRow:
    seq: int
    time: datetime
    advice_label: str
    by: str
    outcome: str | None
    void: Event | None


@dataclass(frozen=True)
class Finding:
    title: str
    start: datetime
    end: datetime
    minutes: int


@dataclass
class DailyReport:
    site: Site
    day: date
    generated_at: datetime
    rules_version: str
    rules_source: str
    site_type_label: str
    checkins: int
    elderly: int
    first_week: int
    languages: list[tuple[str, int]]
    stages: list[tuple[datetime, str, float]]
    measurements: list[MeasurementRow]
    rests: list[SpanRow]
    stops: list[SpanRow]  # 반장이 확인한 실제 작업중지
    advisories: list[SpanRow]  # 지침상 작업중지 권고 구간 (자동)
    alerts: list[AlertRow]
    alerts_total: int
    alerts_failed: int
    measure_gaps: list[Finding]
    rest_gaps: list[Finding]
    stop_gaps: list[Finding]
    voids: list[Event]
    emergencies: list[EmergencyRow]
    verification: Verification
    peak_measured: float | None
    max_level_name: str
    notes: list[str] = field(default_factory=list)

    @property
    def rest_minutes(self) -> int:
        return sum(r.minutes or 0 for r in self.rests)

    @property
    def stop_minutes(self) -> int:
        return sum(s.minutes or 0 for s in self.stops)

    @property
    def advisory_minutes(self) -> int:
        return sum(a.minutes or 0 for a in self.advisories)

    @property
    def findings(self) -> list[Finding]:
        return sorted(self.measure_gaps + self.rest_gaps + self.stop_gaps, key=lambda f: f.start)

    @property
    def valid_measurements(self) -> list[MeasurementRow]:
        return [m for m in self.measurements if m.void is None]


def build_report(engine: Engine, site: Site, day: date, now: datetime | None = None) -> DailyReport:
    now = (now or datetime.now(KST)).astimezone(KST)
    ledger = engine.ledger
    rules = engine.rules
    voided = ledger.voided_seqs(site.id)
    events = ledger.events(site.id, work_date=day)
    live = [e for e in events if e.seq not in voided and e.kind != "void"]
    work_end = at_kst(day, site.work_end)
    day_end = min(work_end, now) if day == now.date() else work_end

    # 출역: 원장에는 근로자 번호만 있으므로 이름·언어는 명단에서 찾습니다
    names = worker_names(engine.conn, site.id)
    checkins = [e for e in live if e.kind == "checkin"]
    languages = Counter(
        row[0]
        for row in engine.conn.execute(
            f"SELECT language FROM workers WHERE id IN ({','.join('?' * len(checkins))})",
            [int(e.payload["worker_id"]) for e in checkins],
        )
    ) if checkins else Counter()

    # 단계
    stage_events = [e for e in live if e.kind == "stage"]
    stages = [(e.occurred_at, e.payload["name"], float(e.payload["apparent_temp"])) for e in stage_events]
    max_level = max((int(e.payload["to_level"]) for e in stage_events), default=0)

    # 측정
    measurements = [
        MeasurementRow(
            seq=e.seq,
            time=e.occurred_at,
            apparent_temp=float(e.payload["apparent_temp"]),
            model_apparent_temp=float(e.payload["model_apparent_temp"]),
            residual=float(e.payload["residual"]),
            by=e.payload.get("by", ""),
            note=e.payload.get("note", ""),
            void=voided.get(e.seq),
        )
        for e in events
        if e.kind == "measurement"
    ]
    valid_times = sorted(m.time for m in measurements if m.void is None)

    rests = _spans(live, "rest_start", "rest_end", rules.rest_min_minutes, is_rest=True)
    stops = _spans(live, "stop_start", "stop_end", None, is_rest=False)
    advisories = _spans(live, "stop_advised_start", "stop_advised_end", None, is_rest=False)

    # 알림: 같은 시각·같은 종류끼리 묶음
    outcomes = {int(e.payload["target_seq"]): e.payload["label"] for e in live if e.kind == "emergency_outcome"}
    emergencies = [
        EmergencyRow(
            seq=e.seq,
            time=e.occurred_at,
            advice_label=e.payload["advice_label"],
            by=e.payload.get("by", ""),
            outcome=outcomes.get(e.seq),
            void=voided.get(e.seq),
        )
        for e in events
        if e.kind == "emergency"
    ]

    alert_events = [e for e in live if e.kind == "alert"]
    grouped: dict[tuple[datetime, str], list[Event]] = {}
    for e in alert_events:
        grouped.setdefault((e.occurred_at, e.payload["alert"]), []).append(e)
    alerts = []
    for (t, kind), items in sorted(grouped.items(), key=lambda kv: kv[0][0]):
        who = [names.get(int(i.payload["worker_id"]), "알 수 없음") for i in items]
        sample = ", ".join(who[:3]) + (f" 외 {len(who) - 3}명" if len(who) > 3 else "")
        alerts.append(
            AlertRow(
                time=t,
                kind=kind,
                label=ALERT_LABELS.get(kind, kind),
                count=len(items),
                failed=sum(1 for i in items if not i.payload.get("ok", True)),
                sample=sample,
            )
        )

    # 이행 점검 1: 예방조치 단계 이상에서 측정 간격
    caution_spans = _level_spans(stage_events, 1, day_end)
    measure_gaps = []
    limit = timedelta(minutes=engine.policy.measure_every_minutes)
    for span_start, span_end in caution_spans:
        points = [span_start] + [t for t in valid_times if span_start <= t <= span_end] + [span_end]
        for a, b in zip(points, points[1:]):
            if b - a > limit:
                measure_gaps.append(Finding("측정 간격 2시간 초과", a, b, _minutes(b - a)))

    # 이행 점검 2: 휴식 의무 구간에서 휴식·작업중지 없이 일한 시간
    rest_spans = _level_spans(stage_events, rules.rest_from_level, day_end)
    breaks = sorted(
        [(r.start, r.end or day_end) for r in rests] + [(s.start, s.end or day_end) for s in stops]
    )
    rest_gaps = []
    rest_limit = timedelta(minutes=rules.rest_every_minutes)
    for span_start, span_end in rest_spans:
        cursor = span_start
        for b_start, b_end in breaks:
            if b_end <= span_start or b_start >= span_end:
                continue
            if b_start - cursor > rest_limit:
                rest_gaps.append(Finding("휴식 없이 2시간 초과 작업", cursor, b_start, _minutes(b_start - cursor)))
            cursor = max(cursor, b_end)
        if span_end - cursor > rest_limit:
            rest_gaps.append(Finding("휴식 없이 2시간 초과 작업", cursor, span_end, _minutes(span_end - cursor)))

    # 이행 점검 3: 작업중지 권고 구간인데 실제 중지 확인이 없는 시간
    stop_gaps = []
    for a in advisories:
        a_end = a.end or day_end
        covered = sum(
            max(0.0, (min(a_end, s.end or day_end) - max(a.start, s.start)).total_seconds()) for s in stops
        )
        uncovered = _minutes(a_end - a.start) - round(covered / 60)
        if uncovered > 10:
            stop_gaps.append(Finding("작업중지 권고 구간에 중지 확인 없음", a.start, a_end, uncovered))

    notes = []
    if day == now.date() and now < work_end:
        notes.append(f"{now:%H:%M} 기준 중간 리포트입니다. 작업 종료 뒤 다시 생성하세요.")
    if not rules.in_season(day):
        notes.append("폭염대책 기간 밖의 날짜입니다.")

    return DailyReport(
        site=site,
        day=day,
        generated_at=now,
        rules_version=rules.version,
        rules_source=rules.source,
        site_type_label=site_type_label(site.site_type),
        checkins=len(checkins),
        elderly=sum(1 for e in checkins if e.payload.get("elderly")),
        first_week=sum(1 for e in checkins if e.payload.get("first_week")),
        languages=[(LANGUAGE_LABELS.get(k, k), v) for k, v in languages.most_common()],
        stages=stages,
        measurements=measurements,
        rests=rests,
        stops=stops,
        advisories=advisories,
        alerts=alerts,
        alerts_total=len(alert_events),
        alerts_failed=sum(a.failed for a in alerts),
        measure_gaps=measure_gaps,
        rest_gaps=rest_gaps,
        stop_gaps=stop_gaps,
        voids=[e for e in events if e.kind == "void"],
        emergencies=emergencies,
        verification=ledger.verify(site.id),
        peak_measured=max((m.apparent_temp for m in measurements if m.void is None), default=None),
        max_level_name=rules.stage_by_level(max_level).name,
        notes=notes,
    )


def _spans(events: list[Event], start_kind: str, end_kind: str, min_minutes: int | None, is_rest: bool):
    rows: list[SpanRow] = []
    open_event: Event | None = None
    for e in events:
        if e.kind == start_kind:
            open_event = e
        elif e.kind == end_kind and open_event is not None:
            rows.append(_span_row(open_event, e, min_minutes, is_rest))
            open_event = None
    if open_event is not None:
        rows.append(_span_row(open_event, None, min_minutes, is_rest))
    return rows


def _span_row(start: Event, end: Event | None, min_minutes: int | None, is_rest: bool) -> SpanRow:
    minutes = int(end.payload["minutes"]) if end is not None else None
    if is_rest:
        if minutes is None:
            detail, flag = "진행 중", True
        elif min_minutes is not None and minutes < min_minutes:
            detail, flag = f"{min_minutes}분 미만", True
        else:
            detail, flag = "충족", False
    else:
        detail = start.payload.get("reason", "")
        flag = minutes is None
    return SpanRow(
        start_seq=start.seq,
        start=start.occurred_at,
        end=end.occurred_at if end is not None else None,
        minutes=minutes,
        headcount=int(start.payload.get("headcount", 0)),
        by=start.payload.get("by", ""),
        detail=detail,
        flag=flag,
    )


def _level_spans(stage_events: list[Event], min_level: int, day_end: datetime) -> list[tuple[datetime, datetime]]:
    spans = []
    start: datetime | None = None
    for e in stage_events:
        level = int(e.payload["to_level"])
        if level >= min_level and start is None:
            start = e.occurred_at
        elif level < min_level and start is not None:
            spans.append((start, e.occurred_at))
            start = None
    if start is not None and day_end > start:
        spans.append((start, day_end))
    return spans


def _minutes(delta: timedelta) -> int:
    return round(delta.total_seconds() / 60)


def hm(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h}시간 {m}분"
    if h:
        return f"{h}시간"
    return f"{m}분"


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------


def template_env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=select_autoescape(["html"]))
    env.filters["hm"] = hm
    env.filters["clock"] = lambda t: t.strftime("%H:%M") if t else "—"
    return env


def render_html(report: DailyReport) -> str:
    return template_env().get_template("report.html").render(r=report)


FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/unfonts-core/UnDotum.ttf",
    "/Library/Fonts/AppleGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf",
)


def find_korean_font() -> str | None:
    configured = os.environ.get("ONSWIM_PDF_FONT")
    if configured:
        return configured if Path(configured).exists() else None
    return next((p for p in FONT_CANDIDATES if Path(p).exists()), None)


def render_pdf(report: DailyReport) -> bytes:
    """reportlab으로 PDF를 만듭니다. 한글 TrueType 글꼴이 필요합니다(ONSWIM_PDF_FONT)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font_path = find_korean_font()
    if font_path is None:
        raise RuntimeError("한글 글꼴을 찾지 못했습니다. ONSWIM_PDF_FONT에 TTF/TTC 경로를 지정하세요.")
    font = "OnswimKR"
    if font not in pdfmetrics.getRegisteredFontNames():
        kwargs = {"subfontIndex": 0} if font_path.lower().endswith(".ttc") else {}
        pdfmetrics.registerFont(TTFont(font, font_path, **kwargs))

    ink = colors.HexColor("#1f2328")
    muted = colors.HexColor("#59636e")
    line = colors.HexColor("#d0d7de")
    warn = colors.HexColor("#b35900")
    h1 = ParagraphStyle("h1", fontName=font, fontSize=16, leading=21, textColor=ink, spaceAfter=2 * mm)
    h2 = ParagraphStyle("h2", fontName=font, fontSize=11.5, leading=16, textColor=ink, spaceBefore=5 * mm,
                        spaceAfter=2 * mm)
    body = ParagraphStyle("body", fontName=font, fontSize=9, leading=13, textColor=ink)
    small = ParagraphStyle("small", fontName=font, fontSize=8, leading=11, textColor=muted)
    cell = ParagraphStyle("cell", fontName=font, fontSize=8.5, leading=11.5, textColor=ink)
    flagged = ParagraphStyle("flag", parent=cell, textColor=warn)

    def table(rows: list[list], widths: list[float], flags: list[bool] | None = None) -> Table:
        data = []
        for i, row in enumerate(rows):
            style = flagged if flags and i > 0 and flags[i - 1] else cell
            data.append([Paragraph(str(v), style) for v in row])
        t = Table(data, colWidths=[w * mm for w in widths], repeatRows=1, hAlign="LEFT")
        t.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f4f7")),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.4, line),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        return t

    r = report
    story: list = [
        Paragraph(f"온열질환 예방 이행 기록 · {r.day:%Y-%m-%d}", h1),
        Paragraph(
            f"{r.site.name} · {r.site.address or '주소 미입력'} · 현장 유형 {r.site_type_label} · "
            f"판정 기준 {r.rules_version}년 지침",
            small,
        ),
        Paragraph(f"생성 {r.generated_at:%Y-%m-%d %H:%M} (서버 시각)", small),
        Spacer(1, 3 * mm),
    ]
    for note in r.notes:
        story.append(Paragraph(note, ParagraphStyle("note", parent=body, textColor=warn)))

    summary = [
        ["항목", "값"],
        ["최고 단계", r.max_level_name],
        ["출역", f"{r.checkins}명 (60세 이상 {r.elderly}명, 투입 첫 주 {r.first_week}명)"],
        ["측정", f"{len(r.valid_measurements)}회" + (f", 최고 {r.peak_measured:.1f}℃" if r.peak_measured else "")],
        ["휴식", f"{len(r.rests)}회, 합계 {hm(r.rest_minutes)}"],
        ["작업중지 확인", f"{len(r.stops)}회, 합계 {hm(r.stop_minutes)}"],
        ["작업중지 권고 구간", f"{len(r.advisories)}회, 합계 {hm(r.advisory_minutes)}"],
        ["알림 발송", f"{r.alerts_total}건" + (f" (실패 {r.alerts_failed}건)" if r.alerts_failed else "")],
        ["응급", f"{len([e for e in r.emergencies if e.void is None])}건"],
        ["확인 필요", f"{len(r.findings)}건"],
    ]
    story.append(table(summary, [40, 130]))

    story.append(Paragraph("확인이 필요한 구간", h2))
    findings = r.findings
    if findings:
        rows = [["구분", "구간", "길이"]] + [
            [f.title, f"{f.start:%H:%M}~{f.end:%H:%M}", hm(f.minutes)] for f in findings
        ]
        story.append(table(rows, [60, 60, 50], [True] * len(findings)))
    else:
        story.append(Paragraph("측정 간격과 휴식 간격 모두 기준 안에 있습니다.", body))

    story.append(Paragraph("측정 일지", h2))
    if r.measurements:
        rows = [["번호", "시각", "실측 체감", "기상청 기준", "차이", "입력자", "비고"]]
        flags = []
        for m in r.measurements:
            note = m.note
            if m.void is not None:
                note = f"취소됨: {m.void.payload['reason']}"
            rows.append([m.seq, f"{m.time:%H:%M}", f"{m.apparent_temp:.1f}℃", f"{m.model_apparent_temp:.1f}℃",
                         f"{m.residual:+.1f}", m.by, note])
            flags.append(m.void is not None)
        story.append(table(rows, [12, 15, 22, 24, 14, 33, 50], flags))
    else:
        story.append(Paragraph("측정 기록이 없습니다.", body))

    story.append(Paragraph("휴식 기록", h2))
    if r.rests:
        rows = [["시작", "종료", "시간", "인원", "기록자", "판정"]] + [
            [f"{s.start:%H:%M}", s.end.strftime("%H:%M") if s.end else "—",
             hm(s.minutes) if s.minutes is not None else "—", f"{s.headcount}명", s.by, s.detail]
            for s in r.rests
        ]
        story.append(table(rows, [20, 20, 25, 18, 40, 47], [s.flag for s in r.rests]))
    else:
        story.append(Paragraph("휴식 기록이 없습니다.", body))

    story.append(Paragraph("작업중지 기록 (반장 확인)", h2))
    if r.stops:
        rows = [["시작", "종료", "시간", "대상 인원", "확인자", "사유"]] + [
            [f"{s.start:%H:%M}", s.end.strftime("%H:%M") if s.end else "진행 중",
             hm(s.minutes) if s.minutes is not None else "—", f"{s.headcount}명", s.by, s.detail]
            for s in r.stops
        ]
        story.append(table(rows, [18, 18, 22, 20, 30, 62], [s.flag for s in r.stops]))
    else:
        story.append(Paragraph("확인된 작업중지 기록이 없습니다.", body))

    if r.advisories:
        story.append(Paragraph("작업중지 권고 구간 (지침 기준, 자동)", h2))
        rows = [["시작", "종료", "길이", "사유"]] + [
            [f"{a.start:%H:%M}", a.end.strftime("%H:%M") if a.end else "진행 중",
             hm(a.minutes) if a.minutes is not None else "—", a.detail]
            for a in r.advisories
        ]
        story.append(table(rows, [20, 20, 25, 105]))
        story.append(Paragraph("권고 구간은 지침상 중지가 권고된 시간이며, 실제 중지 여부는 위의 확인 기록으로만 판단합니다.", small))

    if r.emergencies:
        story.append(Paragraph("응급 버튼 사용", h2))
        rows = [["시각", "안내", "기록자", "결과"]] + [
            [f"{e.time:%H:%M}", e.advice_label, e.by,
             f"취소됨: {e.void.payload['reason']}" if e.void else (e.outcome or "결과 미기록")]
            for e in r.emergencies
        ]
        story.append(table(rows, [18, 62, 40, 50], [e.void is None and e.outcome is None for e in r.emergencies]))
        story.append(Paragraph("증상과 근로자 이름은 저장하지 않습니다.", small))

    story.append(Paragraph("단계 변화", h2))
    if r.stages:
        rows = [["시각", "단계", "현장 체감"]] + [[f"{t:%H:%M}", name, f"{at:.1f}℃"] for t, name, at in r.stages]
        story.append(table(rows, [25, 80, 30]))
    else:
        story.append(Paragraph("단계 변화가 없습니다.", body))

    story.append(Paragraph("알림 발송 기록", h2))
    if r.alerts:
        rows = [["시각", "종류", "건수", "수신자"]] + [
            [f"{a.time:%H:%M}", a.label, f"{a.count}건" + (f" (실패 {a.failed})" if a.failed else ""), a.sample]
            for a in r.alerts
        ]
        story.append(table(rows, [18, 45, 25, 82], [a.failed > 0 for a in r.alerts]))
    else:
        story.append(Paragraph("발송한 알림이 없습니다.", body))

    story.append(Paragraph("기록 무결성", h2))
    v = r.verification
    status = "이상 없음" if v.ok else f"{v.broken_seq}번 기록에서 불일치 발견"
    story.append(Paragraph(f"원장 {v.count}건 해시 체인 검증: {status}", body))
    story.append(Paragraph(f"마지막 해시 {v.last_hash}", small))
    if r.voids:
        story.append(Spacer(1, 2 * mm))
        for e in r.voids:
            story.append(
                Paragraph(
                    f"{e.recorded_at:%H:%M} {e.payload['target_seq']}번 기록 취소 ({e.payload.get('by', '')}): "
                    f"{e.payload['reason']}",
                    small,
                )
            )
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            "온쉼은 기록과 알림을 돕는 도구이며, 작업중지와 휴식 부여의 판단과 책임은 사업주에게 있습니다. "
            "이 기록은 현장에서 입력하고 확인한 내용이며, 자동 항목(단계, 권고 구간, 알림)은 따로 표시했습니다. "
            "기상 자료 출처: 기상청 단기예보 조회서비스(공공데이터포털). 추정 WBGT는 참고값입니다.",
            small,
        )
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
        title=f"온쉼 이행 기록 {r.site.name} {r.day:%Y-%m-%d}",
    )
    doc.build(story)
    return buffer.getvalue()
