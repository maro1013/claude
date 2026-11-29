"""기상청 단기예보 조회서비스(공공데이터포털 VilageFcstInfoService_2.0) 클라이언트.

- 초단기실황 getUltraSrtNcst: 매시 정시 발표, 약 40분 뒤 조회 가능 → 현재값
- 초단기예보 getUltraSrtFcst: 매시 30분 발표, 약 45분 뒤 조회 가능 → 6시간 예보
- 단기예보 getVilageFcst: 02·05·08·11·14·17·20·23시 발표, 약 10분 뒤 조회 가능 → 3일 이상 예보

요청 변수와 호출 한도는 운영 전 공공데이터포털 명세로 다시 확인합니다.
"""

from __future__ import annotations

import json
import threading
import time as _time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import unquote, urlencode
from urllib.request import urlopen

from ..grid import latlon_to_grid
from ..timeutil import KST
from .base import WeatherError, WeatherPoint

BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
VILAGE_BASE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)

Fetch = Callable[[str], str]


def ncst_base(now: datetime) -> tuple[str, str]:
    """초단기실황 발표시각: 정시 발표, 40분 뒤 조회 가능."""
    t = now.astimezone(KST) - timedelta(minutes=40)
    return t.strftime("%Y%m%d"), t.strftime("%H00")


def ultra_fcst_base(now: datetime) -> tuple[str, str]:
    """초단기예보 발표시각: 매시 30분 발표, 45분 뒤 조회 가능."""
    t = now.astimezone(KST) - timedelta(minutes=15)
    if t.minute < 30:
        t -= timedelta(hours=1)
    return t.strftime("%Y%m%d"), t.strftime("%H30")


def vilage_base(now: datetime) -> tuple[str, str]:
    """단기예보 발표시각: 하루 8회 발표, 10분 뒤 조회 가능."""
    t = now.astimezone(KST) - timedelta(minutes=10)
    hours = [h for h in VILAGE_BASE_HOURS if h <= t.hour]
    if not hours:
        t -= timedelta(days=1)
        return t.strftime("%Y%m%d"), "2300"
    return t.strftime("%Y%m%d"), f"{hours[-1]:02d}00"


def _default_fetch(url: str, timeout: float = 10.0) -> str:
    with urlopen(url, timeout=timeout) as resp:  # noqa: S310 - 고정된 https 주소
        return resp.read().decode("utf-8")


class KmaClient:
    def __init__(self, service_key: str, fetch: Fetch | None = None, cache_ttl: float = 600.0):
        if not service_key:
            raise WeatherError("기상청 API 서비스키가 없습니다. ONSWIM_KMA_SERVICE_KEY를 설정하세요.")
        # 공공데이터포털은 인코딩 키와 디코딩 키를 함께 줍니다. 이중 인코딩을 막으려고 디코딩해 둡니다.
        self._key = unquote(service_key) if "%" in service_key else service_key
        self._fetch = fetch or _default_fetch
        self._ttl = cache_ttl
        self._cache: dict[str, tuple[float, list[dict]]] = {}
        self._lock = threading.Lock()

    def items(self, operation: str, base_date: str, base_time: str, nx: int, ny: int) -> list[dict]:
        cache_key = f"{operation}:{base_date}{base_time}:{nx},{ny}"
        with self._lock:
            hit = self._cache.get(cache_key)
            if hit and _time.monotonic() - hit[0] < self._ttl:
                return hit[1]

        rows: list[dict] = []
        page = 1
        while True:
            query = urlencode(
                {
                    "serviceKey": self._key,
                    "pageNo": page,
                    "numOfRows": 1000,
                    "dataType": "JSON",
                    "base_date": base_date,
                    "base_time": base_time,
                    "nx": nx,
                    "ny": ny,
                }
            )
            body = self._fetch(f"{BASE_URL}/{operation}?{query}")
            items, total = _parse_body(body)
            rows.extend(items)
            if len(rows) >= total or not items:
                break
            page += 1

        with self._lock:
            self._cache[cache_key] = (_time.monotonic(), rows)
        return rows


def _parse_body(body: str) -> tuple[list[dict], int]:
    try:
        data = json.loads(body)
    except ValueError as exc:
        # 서비스키 오류 등은 dataType과 상관없이 XML로 옵니다.
        raise WeatherError(f"기상청 API 응답이 JSON이 아닙니다: {body[:200]!r}") from exc
    try:
        header = data["response"]["header"]
        if header.get("resultCode") != "00":
            raise WeatherError(f"기상청 API 오류 {header.get('resultCode')}: {header.get('resultMsg')}")
        payload = data["response"]["body"]
        items = payload["items"]["item"]
        return list(items), int(payload.get("totalCount", len(items)))
    except (KeyError, TypeError) as exc:
        raise WeatherError(f"기상청 API 응답 형식이 예상과 다릅니다: {body[:200]!r}") from exc


def _to_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # 기상청은 결측을 -999, +900 이상 값으로 표기합니다.
    if number <= -900 or number >= 900:
        return None
    return number


def parse_forecast(items: list[dict], temp_category: str, source: str) -> list[WeatherPoint]:
    grouped: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for item in items:
        grouped[(item["fcstDate"], item["fcstTime"])][item["category"]] = item["fcstValue"]
    points: list[WeatherPoint] = []
    for (fdate, ftime), values in sorted(grouped.items()):
        temp = _to_float(values.get(temp_category))
        humidity = _to_float(values.get("REH"))
        if temp is None or humidity is None:
            continue
        sky = _to_float(values.get("SKY"))
        points.append(
            WeatherPoint(
                time=datetime.strptime(fdate + ftime, "%Y%m%d%H%M").replace(tzinfo=KST),
                temp=temp,
                humidity=humidity,
                wind=_to_float(values.get("WSD")),
                sky=int(sky) if sky is not None else None,
                source=source,
            )
        )
    return points


def parse_observation(items: list[dict]) -> WeatherPoint:
    values = {item["category"]: item["obsrValue"] for item in items}
    temp = _to_float(values.get("T1H"))
    humidity = _to_float(values.get("REH"))
    if temp is None or humidity is None or not items:
        raise WeatherError("초단기실황에 기온·습도 값이 없습니다.")
    first = items[0]
    return WeatherPoint(
        time=datetime.strptime(first["baseDate"] + first["baseTime"], "%Y%m%d%H%M").replace(tzinfo=KST),
        temp=temp,
        humidity=humidity,
        wind=_to_float(values.get("WSD")),
        source="observed",
    )


class KmaProvider:
    name = "kma"

    def __init__(self, client: KmaClient):
        self.client = client

    def current(self, lat: float, lon: float, now: datetime) -> WeatherPoint:
        nx, ny = latlon_to_grid(lat, lon)
        items = self.client.items("getUltraSrtNcst", *ncst_base(now), nx, ny)
        return parse_observation(items)

    def hourly(self, lat: float, lon: float, now: datetime, hours: int = 72) -> list[WeatherPoint]:
        nx, ny = latlon_to_grid(lat, lon)
        by_time: dict[datetime, WeatherPoint] = {}
        for point in parse_forecast(
            self.client.items("getVilageFcst", *vilage_base(now), nx, ny), "TMP", "forecast"
        ):
            by_time[point.time] = point
        # 앞쪽 6시간은 더 자주 갱신되는 초단기예보로 덮어씁니다.
        try:
            ultra = self.client.items("getUltraSrtFcst", *ultra_fcst_base(now), nx, ny)
        except WeatherError:
            ultra = []
        for point in parse_forecast(ultra, "T1H", "ultra_forecast"):
            by_time[point.time] = point
        start = now.astimezone(KST).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=hours)
        return [p for t, p in sorted(by_time.items()) if start <= t < end]
