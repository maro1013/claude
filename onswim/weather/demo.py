"""서비스키 없이 개발·시연할 때 쓰는 합성 기상 공급자.

새벽 5시 최저, 오후 3시 최고인 일변화 곡선을 만들고, 습도는 기온과 반대로 움직입니다.
같은 날짜에는 항상 같은 값을 돌려줍니다.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from ..timeutil import KST
from .base import WeatherPoint


class DemoProvider:
    name = "demo"

    def __init__(
        self,
        t_min: float = 26.0,
        t_max: float = 34.0,
        rh_max: float = 85.0,
        rh_min: float = 55.0,
        wind: float = 1.5,
        daily_variation: bool = True,
    ):
        self.t_min = t_min
        self.t_max = t_max
        self.rh_max = rh_max
        self.rh_min = rh_min
        self.wind = wind
        self.daily_variation = daily_variation

    def _offset(self, t: datetime) -> float:
        """날짜마다 -1.5~+1.5℃ 사이의 고정 변동. 자정에 값이 튀지 않게 이웃 날과 보간합니다."""
        if not self.daily_variation:
            return 0.0
        day = t.date().toordinal()
        frac = (t.hour + t.minute / 60.0) / 24.0
        today, tomorrow = _day_offset(day), _day_offset(day + 1)
        return today + (tomorrow - today) * frac

    def sample(self, t: datetime) -> WeatherPoint:
        t = t.astimezone(KST)
        hour = t.hour + t.minute / 60.0 + t.second / 3600.0
        offset = self._offset(t)
        lo, hi = self.t_min + offset, self.t_max + offset
        if 5.0 <= hour <= 15.0:
            frac = (1 - math.cos(math.pi * (hour - 5.0) / 10.0)) / 2
        else:
            since_peak = (hour - 15.0) % 24.0  # 15시 → 다음 날 5시, 14시간
            frac = 1 - (1 - math.cos(math.pi * since_peak / 14.0)) / 2
        temp = lo + (hi - lo) * frac
        humidity = self.rh_max - (self.rh_max - self.rh_min) * frac
        return WeatherPoint(
            time=t,
            temp=round(temp, 1),
            humidity=round(humidity),
            wind=self.wind,
            sky=1,
            source="demo",
        )

    def current(self, lat: float, lon: float, now: datetime) -> WeatherPoint:
        return self.sample(now)

    def hourly(self, lat: float, lon: float, now: datetime, hours: int = 72) -> list[WeatherPoint]:
        start = now.astimezone(KST).replace(minute=0, second=0, microsecond=0)
        return [self.sample(start + timedelta(hours=i)) for i in range(hours)]


def _day_offset(ordinal: int) -> float:
    return ((ordinal * 37) % 7 - 3) * 0.5
