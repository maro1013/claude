from __future__ import annotations

from .base import WeatherError, WeatherPoint, WeatherProvider
from .demo import DemoProvider
from .kma import KmaClient, KmaProvider


def make_provider(kind: str, service_key: str | None = None) -> WeatherProvider:
    """`demo` 또는 `kma` 공급자를 만듭니다."""
    if kind == "demo":
        return DemoProvider()
    if kind == "kma":
        return KmaProvider(KmaClient(service_key or ""))
    raise WeatherError(f"알 수 없는 기상 공급자: {kind}")


__all__ = [
    "DemoProvider",
    "KmaClient",
    "KmaProvider",
    "WeatherError",
    "WeatherPoint",
    "WeatherProvider",
    "make_provider",
]
