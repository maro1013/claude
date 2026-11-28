"""열 스트레스 지표 계산.

- 습구온도: Stull(2011) 경험식
- 여름철 체감온도: 기상청 산출식 (Stull 습구온도 기반)
- 추정 WBGT: 호주 기상청(BoM) 약식 근사식

추정 WBGT는 일사·흑구온도를 쓰지 않는 약식값입니다. 기획서의 TgKMA2006
흑구온도 모델은 원문 계수 확인 뒤 `estimate_wbgt`를 교체해 반영합니다.
"""

from __future__ import annotations

import math


def wet_bulb_stull(temp_c: float, rh: float) -> float:
    """Stull(2011) 습구온도(℃). 기온 -20~50℃, 상대습도 5~99%에서 유효."""
    rh = _clamp(rh, 5.0, 99.0)
    return (
        temp_c * math.atan(0.151977 * math.sqrt(rh + 8.313659))
        + math.atan(temp_c + rh)
        - math.atan(rh - 1.676331)
        + 0.00391838 * rh**1.5 * math.atan(0.023101 * rh)
        - 4.686035
    )


def apparent_temp_summer(temp_c: float, rh: float) -> float:
    """기상청 여름철(5~9월) 체감온도(℃)."""
    tw = wet_bulb_stull(temp_c, rh)
    return (
        -0.2442
        + 0.55399 * tw
        + 0.45535 * temp_c
        - 0.0022 * tw * tw
        + 0.00278 * tw * temp_c
        + 3.0
    )


def vapor_pressure_hpa(temp_c: float, rh: float) -> float:
    """수증기압(hPa). 포화수증기압은 Magnus 식."""
    return rh / 100.0 * 6.105 * math.exp(17.27 * temp_c / (237.7 + temp_c))


def estimate_wbgt(temp_c: float, rh: float) -> float:
    """추정 WBGT(℃). BoM 근사식: 0.567·Ta + 0.393·e + 3.94.

    중간 이상 일사, 약한 바람을 가정한 값이라 맑은 날 옥외 작업장에서는
    실제보다 낮을 수 있습니다. 판정은 체감온도로 하고 WBGT는 참고로 씁니다.
    """
    return 0.567 * temp_c + 0.393 * vapor_pressure_hpa(temp_c, rh) + 3.94


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
