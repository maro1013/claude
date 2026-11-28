"""현장 보정: 기상청 값과 우리 현장 실측의 차이를 메웁니다.

보정값 = 현장 유형 기본값(사전값)과 최근 실측 잔차(실측 − 모델)의 가중 평균.
실측은 최근 것일수록 무겁게 보고(반감기), 사전값은 실측 1회만큼의 무게를 둡니다.
현장 유형 기본값은 파일럿 전 가정값이며, 측정이 쌓이면 실측 잔차가 이를 대신합니다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

SITE_TYPES: dict[str, tuple[str, float]] = {
    "general": ("일반 옥외", 0.0),
    "concrete": ("콘크리트 바닥·슬래브", 1.5),
    "steel": ("철골·지붕 위", 3.0),
    "shaded": ("차양·부분 실내", -1.0),
}

HALF_LIFE_HOURS = 72.0
PRIOR_WEIGHT = 1.0
LOOKBACK_DAYS = 14
MAX_ABS_OFFSET = 10.0


@dataclass(frozen=True)
class Correction:
    offset: float
    prior: float
    measurements: int
    mean_residual: float | None

    @property
    def basis(self) -> str:
        if self.measurements == 0:
            return "현장 유형 기본값 · 실측 없음"
        return f"최근 실측 {self.measurements}회, 평균 차이 {self.mean_residual:+.1f}℃ 반영"


def site_type_label(site_type: str) -> str:
    return SITE_TYPES.get(site_type, SITE_TYPES["general"])[0]


def site_type_prior(site_type: str) -> float:
    return SITE_TYPES.get(site_type, SITE_TYPES["general"])[1]


def compute_correction(
    site_type: str, residuals: list[tuple[datetime, float]], now: datetime
) -> Correction:
    """`residuals`: (측정 시각, 실측 체감 − 모델 체감) 목록."""
    prior = site_type_prior(site_type)
    recent = [
        (t, r)
        for t, r in residuals
        if t <= now and (now - t).total_seconds() <= LOOKBACK_DAYS * 86400
    ]
    if not recent:
        return Correction(offset=prior, prior=prior, measurements=0, mean_residual=None)
    weighted = 0.0
    total = 0.0
    for t, r in recent:
        age_h = (now - t).total_seconds() / 3600.0
        w = 0.5 ** (age_h / HALF_LIFE_HOURS)
        weighted += w * r
        total += w
    offset = (PRIOR_WEIGHT * prior + weighted) / (PRIOR_WEIGHT + total)
    offset = max(-MAX_ABS_OFFSET, min(MAX_ABS_OFFSET, offset))
    mean = sum(r for _, r in recent) / len(recent)
    return Correction(offset=round(offset, 2), prior=prior, measurements=len(recent), mean_residual=mean)
