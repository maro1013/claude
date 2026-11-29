"""환경 변수 설정."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    db_path: str = "onswim.db"
    weather: str = "demo"  # demo | kma
    kma_service_key: str = ""  # 공공데이터포털 서비스키 (기상청·국립중앙의료원 공용)
    ruleset: str = "heat_2026"
    tick_minutes: int = 10  # 0이면 자동 평가를 끕니다
    public_url: str = ""  # 출역 QR·응급 링크에 넣을 외부 주소 (예: https://onswim.example.com)

    # 알림 발송
    notifier: str = "log"  # log | solapi
    solapi_api_key: str = ""
    solapi_api_secret: str = ""
    solapi_sender: str = ""  # 사전 등록한 발신번호
    kakao_pf_id: str = ""  # 카카오 비즈니스 채널(플러스친구) ID, 알림톡용
    alimtalk_templates: dict[str, str] = field(default_factory=dict)  # 알림 종류 → 승인된 템플릿 ID
    notify_redirect_to: str = ""  # 설정하면 모든 알림을 이 번호로만 보냄 (시험용)

    # 응급실 정보
    er: str = "demo"  # demo | nemc

    # 로그인
    session_hours: float = 12.0
    cookie_secure: bool | None = None  # None이면 public_url이 https일 때만 Secure 쿠키

    @property
    def secure_cookie(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        templates_raw = env("ONSWIM_ALIMTALK_TEMPLATES", "").strip()
        try:
            templates = json.loads(templates_raw) if templates_raw else {}
        except ValueError as exc:
            raise ValueError("ONSWIM_ALIMTALK_TEMPLATES는 {\"rest_due\": \"템플릿ID\"} 형식의 JSON이어야 합니다.") from exc
        return cls(
            db_path=env("ONSWIM_DB", cls.db_path),
            weather=env("ONSWIM_WEATHER", cls.weather),
            kma_service_key=env("ONSWIM_DATA_GO_KR_KEY") or env("ONSWIM_KMA_SERVICE_KEY", ""),
            ruleset=env("ONSWIM_RULESET", cls.ruleset),
            tick_minutes=int(env("ONSWIM_TICK_MINUTES", cls.tick_minutes)),
            public_url=env("ONSWIM_PUBLIC_URL", "").rstrip("/"),
            notifier=env("ONSWIM_NOTIFIER", cls.notifier),
            solapi_api_key=env("ONSWIM_SOLAPI_API_KEY", ""),
            solapi_api_secret=env("ONSWIM_SOLAPI_API_SECRET", ""),
            solapi_sender=env("ONSWIM_SOLAPI_SENDER", ""),
            kakao_pf_id=env("ONSWIM_KAKAO_PF_ID", ""),
            alimtalk_templates=templates,
            notify_redirect_to=env("ONSWIM_NOTIFY_REDIRECT_TO", ""),
            er=env("ONSWIM_ER", cls.er),
            session_hours=float(env("ONSWIM_SESSION_HOURS", cls.session_hours)),
            cookie_secure=_bool(env("ONSWIM_COOKIE_SECURE")),
        )


def _bool(value: str | None) -> bool | None:
    if value is None or value.strip() == "":
        return None
    return value.strip().lower() in ("1", "true", "yes", "on")
