"""대시보드용 인라인 SVG 차트 좌표 계산."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..engine import HourPoint
from ..rules import RuleSet

# 단계 → 상태 색 역할 (CSS 변수 이름)
LEVEL_ROLE = {0: "normal", 1: "warning", 2: "serious", 3: "critical", 4: "critical"}
SHORT_NAME = {1: "예방조치", 2: "휴식 의무", 3: "오후 중지", 4: "작업중지"}


def slot_view(requirement) -> tuple[str, str]:
    """시간표 칸의 색 역할과 짧은 표시: 해야 할 조치 기준."""
    if requirement.stop_required:
        return "critical", "중지"
    if requirement.rest_required:
        return "serious", "휴식"
    if requirement.stage.level >= 1:
        return "warning", "예방"
    return "normal", "정상"


@dataclass(frozen=True)
class Threshold:
    y: float
    value: float
    label: str
    role: str


@dataclass(frozen=True)
class Tick:
    pos: float
    label: str


@dataclass(frozen=True)
class ForecastChart:
    width: int
    height: int
    left: int
    right: int
    top: int
    bottom: int
    path: str
    area: str
    thresholds: list[Threshold]
    y_ticks: list[Tick]
    x_ticks: list[Tick]
    day_lines: list[Tick]
    peak: tuple[float, float, str, str] | None  # x, y, 표시, text-anchor
    points: list[dict]


def forecast_chart(hourly: list[HourPoint], rules: RuleSet, width: int = 760, height: int = 260) -> ForecastChart | None:
    if len(hourly) < 2:
        return None
    left, right, top, bottom = 40, 96, 16, 28
    plot_w, plot_h = width - left - right, height - top - bottom
    values = [h.apparent_temp for h in hourly]
    y_min = math.floor(min(values) - 1)
    y_max = math.ceil(max(max(values) + 1, rules.threshold(rules.rest_from_level) + 2))
    if (y_max - y_min) % 2:
        y_max += 1

    t0 = hourly[0].time
    span = (hourly[-1].time - t0).total_seconds()

    def x(t) -> float:
        return left + plot_w * (t - t0).total_seconds() / span

    def y(v: float) -> float:
        return top + plot_h * (y_max - v) / (y_max - y_min)

    coords = [(x(h.time), y(h.apparent_temp)) for h in hourly]
    path = "M" + " L".join(f"{a:.1f},{b:.1f}" for a, b in coords)
    base = top + plot_h
    area = path + f" L{coords[-1][0]:.1f},{base:.1f} L{coords[0][0]:.1f},{base:.1f} Z"

    thresholds = []
    for stage in rules.stages:
        v = stage.min_apparent_temp
        if v is not None and y_min <= v <= y_max:
            thresholds.append(Threshold(y=y(v), value=v, label=f"{v:g}℃ {SHORT_NAME.get(stage.level, stage.name)}", role=LEVEL_ROLE[stage.level]))

    step = 2
    y_ticks = [Tick(y(v), f"{v}") for v in range(int(y_min), int(y_max) + 1, step)]

    x_ticks, day_lines = [], []
    for h in hourly:
        if h.time.hour == 0:
            day_lines.append(Tick(x(h.time), f"{h.time.month}/{h.time.day}"))
        if h.time.hour in (6, 12, 18):
            x_ticks.append(Tick(x(h.time), f"{h.time.hour}시"))

    peak_point = max(hourly, key=lambda h: h.apparent_temp)
    px = x(peak_point.time)
    anchor = "start" if px < left + 40 else "end" if px > width - right - 40 else "middle"
    peak = (px, y(peak_point.apparent_temp), f"{peak_point.apparent_temp:.1f}℃", anchor)

    points = [
        {
            "x": round(cx, 1),
            "y": round(cy, 1),
            "t": f"{h.time.month}/{h.time.day} {h.time:%H}시",
            "at": round(h.apparent_temp, 1),
            "model": round(h.model_apparent_temp, 1),
            "temp": h.temp,
            "rh": h.humidity,
            "stage": rules.stage_by_level(h.level).name,
        }
        for h, (cx, cy) in zip(hourly, coords)
    ]
    return ForecastChart(
        width=width,
        height=height,
        left=left,
        right=right,
        top=top,
        bottom=bottom,
        path=path,
        area=area,
        thresholds=thresholds,
        y_ticks=y_ticks,
        x_ticks=x_ticks,
        day_lines=day_lines,
        peak=peak,
        points=points,
    )
