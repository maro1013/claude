from datetime import date, datetime, time, timedelta

import pytest

from onswim.grid import latlon_to_grid
from onswim.rules import estimate_crossing, load_ruleset, plan_day
from onswim.thermal import apparent_temp_summer, estimate_wbgt, vapor_pressure_hpa, wet_bulb_stull
from onswim.timeutil import KST

RULES = load_ruleset()


def kst(h, m=0, d=date(2027, 7, 20)):
    return datetime.combine(d, time(h, m), tzinfo=KST)


def test_stull_wet_bulb_reference_value():
    # Stull(2011) 논문 예시: 20℃, 50% → 13.7℃
    assert wet_bulb_stull(20, 50) == pytest.approx(13.7, abs=0.05)


def test_summer_apparent_temp_rises_with_humidity():
    values = [apparent_temp_summer(33, rh) for rh in (40, 50, 60, 70, 80)]
    assert values == sorted(values)
    assert apparent_temp_summer(33, 60) == pytest.approx(33.5, abs=0.1)
    assert apparent_temp_summer(35, 55) == pytest.approx(35.0, abs=0.1)


def test_wbgt_estimate_matches_bom_formula():
    e = vapor_pressure_hpa(34, 55)
    assert estimate_wbgt(34, 55) == pytest.approx(0.567 * 34 + 0.393 * e + 3.94)


@pytest.mark.parametrize(
    "lat, lon, grid",
    [
        (37.5665, 126.9780, (60, 127)),  # 서울
        (37.4563, 126.7052, (55, 124)),  # 인천
        (35.1796, 129.0756, (98, 76)),  # 부산
        (33.4996, 126.5312, (53, 38)),  # 제주
    ],
)
def test_latlon_to_kma_grid(lat, lon, grid):
    assert latlon_to_grid(lat, lon) == grid


@pytest.mark.parametrize(
    "at, level, name",
    [(30.9, 0, "정상"), (31.0, 1, "예방조치"), (33.0, 2, "휴식 의무"), (35.0, 3, "오후 작업중지 권고"), (38.0, 4, "작업중지 권고")],
)
def test_stage_thresholds(at, level, name):
    stage = RULES.stage_for(at)
    assert (stage.level, stage.name) == (level, name)


def test_afternoon_stop_window_is_14_to_17():
    assert not RULES.requirement(35.5, kst(13, 59)).stop_required
    assert RULES.requirement(35.5, kst(14, 0)).stop_required
    assert RULES.requirement(35.5, kst(16, 59)).stop_required
    assert not RULES.requirement(35.5, kst(17, 0)).stop_required
    # 38℃ 이상은 시간과 상관없이 중지
    assert RULES.requirement(38.0, kst(9, 0)).stop_required
    # 33℃ 이상은 휴식 의무
    req = RULES.requirement(33.2, kst(10, 0))
    assert req.rest_required and not req.stop_required


def test_plan_day_merges_bands_and_summarizes():
    day = date(2027, 7, 20)
    temps = {7: 29, 8: 30, 9: 31.5, 10: 32, 11: 33.2, 12: 34, 13: 35.1, 14: 35.5, 15: 35.8, 16: 35.2, 17: 34}
    series = [(kst(h), v) for h, v in temps.items()]
    plan = plan_day(series, day, time(7), time(18), RULES)
    assert [s.start.hour for s in plan.slots] == list(range(7, 18))
    summary = list(plan.summary)
    assert "11~18시 체감 33℃ 이상 (휴식 의무)" in summary
    assert "13~17시 체감 35℃ 이상 (오후 작업중지 권고)" in summary
    assert "14~17시 옥외작업 중지 구간" in summary
    assert "중작업은 11시 이전에 배치하세요." in summary
    assert plan.peak.start.hour == 15


def test_plan_day_without_risk():
    series = [(kst(h), 28.0) for h in range(7, 18)]
    plan = plan_day(series, date(2027, 7, 20), time(7), time(18), RULES)
    assert plan.bands == ()
    assert plan.summary[0] == "작업 시간 중 휴식 의무 구간이 없습니다."


def test_estimate_crossing_interpolates():
    series = [(kst(10), 32.0), (kst(11), 34.0)]
    crossing = estimate_crossing(series, 33.0, kst(10, 0), timedelta(minutes=45))
    assert crossing == kst(10, 30)
    assert estimate_crossing(series, 33.0, kst(9, 30), timedelta(minutes=30)) is None
    # 이미 넘은 상태면 지금 시각
    assert estimate_crossing(series, 31.0, kst(10, 15), timedelta(minutes=30)) == kst(10, 15)


def test_load_ruleset_from_path(tmp_path):
    import json
    from importlib import resources

    raw = json.loads(resources.files("onswim.rules").joinpath("heat_2026.json").read_text(encoding="utf-8"))
    raw["version"] = "2027"
    raw["stages"][1]["min_apparent_temp"] = 32
    path = tmp_path / "heat_2027.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    rules = load_ruleset(str(path))
    assert rules.version == "2027"
    assert rules.stage_for(32.0).name == "휴식 의무"
    assert rules.in_season(date(2027, 5, 15)) and not rules.in_season(date(2027, 10, 1))
