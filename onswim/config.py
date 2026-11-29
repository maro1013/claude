"""환경 변수 설정."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str = "onswim.db"
    weather: str = "demo"  # demo | kma
    kma_service_key: str = ""
    ruleset: str = "heat_2026"
    tick_minutes: int = 10  # 0이면 자동 평가를 끕니다
    public_url: str = ""  # 출역 QR에 넣을 외부 주소 (예: https://onswim.example.com)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("ONSWIM_DB", cls.db_path),
            weather=os.environ.get("ONSWIM_WEATHER", cls.weather),
            kma_service_key=os.environ.get("ONSWIM_KMA_SERVICE_KEY", ""),
            ruleset=os.environ.get("ONSWIM_RULESET", cls.ruleset),
            tick_minutes=int(os.environ.get("ONSWIM_TICK_MINUTES", cls.tick_minutes)),
            public_url=os.environ.get("ONSWIM_PUBLIC_URL", "").rstrip("/"),
        )
