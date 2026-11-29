from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class WeatherPoint:
    """한 시각의 기상값. `time`은 KST tz-aware 정시(관측은 관측 시각)."""

    time: datetime
    temp: float  # ℃
    humidity: float  # %
    wind: float | None = None  # m/s
    sky: int | None = None  # 1 맑음, 3 구름많음, 4 흐림
    source: str = "forecast"  # observed | ultra_forecast | forecast | demo


class WeatherError(RuntimeError):
    pass


class WeatherProvider(Protocol):
    name: str

    def current(self, lat: float, lon: float, now: datetime) -> WeatherPoint: ...

    def hourly(self, lat: float, lon: float, now: datetime, hours: int = 72) -> list[WeatherPoint]:
        """`now`가 속한 정시부터 `hours`시간의 시간대별 예보."""
        ...
