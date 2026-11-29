"""폭염 단계 판정 규칙.

기준값과 조문은 해마다 바뀌므로 규칙은 JSON 파일(`heat_<연도>.json`)로 두고
코드와 분리합니다. 새 지침이 나오면 파일을 추가하고 `ONSWIM_RULESET`으로 고릅니다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from importlib import resources
from pathlib import Path


@dataclass(frozen=True)
class Stage:
    level: int
    min_apparent_temp: float | None
    name: str
    mandatory: bool
    action: str


NORMAL = Stage(level=0, min_apparent_temp=None, name="정상", mandatory=False, action="평소대로 작업합니다.")


@dataclass(frozen=True)
class Requirement:
    stage: Stage
    rest_required: bool
    stop_required: bool
    stop_reason: str | None


@dataclass(frozen=True)
class RuleSet:
    version: str
    source: str
    season_start: tuple[int, int]
    season_end: tuple[int, int]
    stages: tuple[Stage, ...]  # level 오름차순, NORMAL 제외
    rest_from_level: int
    rest_every_minutes: int
    rest_min_minutes: int
    afternoon_stop_from_level: int
    afternoon_window: tuple[time, time]
    all_day_stop_from_level: int

    def stage_for(self, apparent_temp: float) -> Stage:
        current = NORMAL
        for stage in self.stages:
            if stage.min_apparent_temp is not None and apparent_temp >= stage.min_apparent_temp:
                current = stage
        return current

    def stage_by_level(self, level: int) -> Stage:
        if level == 0:
            return NORMAL
        for stage in self.stages:
            if stage.level == level:
                return stage
        raise KeyError(level)

    def threshold(self, level: int) -> float:
        value = self.stage_by_level(level).min_apparent_temp
        if value is None:
            raise ValueError(f"level {level} has no threshold")
        return value

    def in_afternoon_window(self, at: datetime) -> bool:
        start, end = self.afternoon_window
        return start <= at.time() < end

    def requirement(self, apparent_temp: float, at: datetime) -> Requirement:
        stage = self.stage_for(apparent_temp)
        rest_required = stage.level >= self.rest_from_level
        if stage.level >= self.all_day_stop_from_level:
            return Requirement(stage, rest_required, True, f"체감 {self.threshold(stage.level):g}℃ 이상")
        if stage.level >= self.afternoon_stop_from_level and self.in_afternoon_window(at):
            start, end = self.afternoon_window
            reason = f"체감 {self.threshold(self.afternoon_stop_from_level):g}℃ 이상, {start:%H}~{end:%H}시"
            return Requirement(stage, rest_required, True, reason)
        return Requirement(stage, rest_required, False, None)

    def in_season(self, day: date) -> bool:
        key = (day.month, day.day)
        return self.season_start <= key <= self.season_end


def load_ruleset(name_or_path: str | None = None) -> RuleSet:
    """`heat_2026` 같은 내장 규칙 이름이나 JSON 파일 경로로 규칙을 읽습니다."""
    name_or_path = name_or_path or "heat_2026"
    path = Path(name_or_path)
    if path.suffix == ".json" and path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
    else:
        text = resources.files(__name__).joinpath(f"{name_or_path}.json").read_text(encoding="utf-8")
        raw = json.loads(text)
    return _parse(raw)


def _parse(raw: dict) -> RuleSet:
    stages = tuple(
        sorted(
            (
                Stage(
                    level=int(s["level"]),
                    min_apparent_temp=float(s["min_apparent_temp"]),
                    name=s["name"],
                    mandatory=bool(s["mandatory"]),
                    action=s["action"],
                )
                for s in raw["stages"]
            ),
            key=lambda s: s.level,
        )
    )
    start_m, start_d = (int(x) for x in raw["season"]["start"].split("-"))
    end_m, end_d = (int(x) for x in raw["season"]["end"].split("-"))
    win_start, win_end = (time.fromisoformat(x) for x in raw["stop"]["afternoon_window"])
    return RuleSet(
        version=str(raw["version"]),
        source=raw.get("source", ""),
        season_start=(start_m, start_d),
        season_end=(end_m, end_d),
        stages=stages,
        rest_from_level=int(raw["rest"]["from_level"]),
        rest_every_minutes=int(raw["rest"]["every_minutes"]),
        rest_min_minutes=int(raw["rest"]["min_minutes"]),
        afternoon_stop_from_level=int(raw["stop"]["afternoon_from_level"]),
        afternoon_window=(win_start, win_end),
        all_day_stop_from_level=int(raw["stop"]["all_day_from_level"]),
    )


# ---------------------------------------------------------------------------
# 시간대별 판정: 내일 작업 시간표와 단계 진입 시각 추정
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    start: datetime  # 정시, 1시간 구간의 시작
    apparent_temp: float
    requirement: Requirement


@dataclass(frozen=True)
class Band:
    start: datetime
    end: datetime
    label: str


@dataclass(frozen=True)
class DayPlan:
    day: date
    slots: tuple[Slot, ...]
    bands: tuple[Band, ...]
    peak: Slot | None
    summary: tuple[str, ...]


def plan_day(
    series: list[tuple[datetime, float]],
    day: date,
    work_start: time,
    work_end: time,
    rules: RuleSet,
) -> DayPlan:
    """시간대별 체감온도 예보로 하루 작업 시간표(위험 구간)를 만듭니다.

    `series`의 각 값은 해당 정시부터 1시간 구간을 대표합니다.
    """
    slots = tuple(
        Slot(t, at, rules.requirement(at, t))
        for t, at in sorted(series)
        if t.date() == day and work_start <= t.time() < work_end
    )
    bands: list[Band] = []
    for stage in rules.stages:
        if stage.level < rules.rest_from_level:
            continue
        label = f"체감 {stage.min_apparent_temp:g}℃ 이상 ({stage.name})"
        bands.extend(_merge(slots, lambda s, lv=stage.level: s.requirement.stage.level >= lv, label))
    stop_bands = _merge(slots, lambda s: s.requirement.stop_required, "옥외작업 중지 구간")
    bands.extend(stop_bands)

    peak = max(slots, key=lambda s: s.apparent_temp) if slots else None
    summary: list[str] = []
    for band in bands:
        summary.append(f"{_hh(band.start)}~{_hh(band.end)}시 {band.label}")
    if not bands and slots:
        summary.append("작업 시간 중 휴식 의무 구간이 없습니다.")
    if peak is not None:
        summary.append(f"최고 체감 {peak.apparent_temp:.1f}℃ ({peak.start:%H}시)")
    rest_start = next((s.start for s in slots if s.requirement.rest_required), None)
    if rest_start is not None and rest_start > slots[0].start:
        summary.append(f"중작업은 {rest_start:%H}시 이전에 배치하세요.")
    return DayPlan(day=day, slots=slots, bands=tuple(bands), peak=peak, summary=tuple(summary))


def estimate_crossing(
    series: list[tuple[datetime, float]], threshold: float, after: datetime, within: timedelta
) -> datetime | None:
    """`after` 이후 `within` 안에 체감온도가 `threshold`를 넘는 시각을 선형 보간으로 추정."""
    points = sorted(series)
    limit = after + within
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if t1 <= after or t0 > limit:
            continue
        if v0 >= threshold:
            crossing = t0
        elif v1 >= threshold:
            ratio = (threshold - v0) / (v1 - v0)
            crossing = t0 + (t1 - t0) * ratio
        else:
            continue
        crossing = max(crossing, after)
        if crossing <= limit:
            return crossing
        return None
    return None


def _merge(slots: tuple[Slot, ...], predicate, label: str) -> list[Band]:
    bands: list[Band] = []
    start: datetime | None = None
    prev: Slot | None = None
    for slot in slots:
        hit = predicate(slot)
        contiguous = prev is not None and slot.start - prev.start == timedelta(hours=1)
        if hit and start is None:
            start = slot.start
        elif start is not None and (not hit or not contiguous):
            assert prev is not None
            bands.append(Band(start, prev.start + timedelta(hours=1), label))
            start = slot.start if hit else None
        prev = slot
    if start is not None and prev is not None:
        bands.append(Band(start, prev.start + timedelta(hours=1), label))
    return bands


def _hh(t: datetime) -> str:
    return f"{t.hour:02d}"
