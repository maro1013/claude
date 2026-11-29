import json
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest

from onswim.timeutil import KST
from onswim.weather import KmaClient, KmaProvider, WeatherError
from onswim.weather.kma import ncst_base, ultra_fcst_base, vilage_base


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=KST)


@pytest.mark.parametrize(
    "now, expected",
    [("2027-07-20 10:39", ("20270720", "0900")), ("2027-07-20 10:40", ("20270720", "1000")),
     ("2027-07-20 00:10", ("20270719", "2300"))],
)
def test_ncst_base(now, expected):
    assert ncst_base(at(now)) == expected


@pytest.mark.parametrize(
    "now, expected",
    [("2027-07-20 10:44", ("20270720", "0930")), ("2027-07-20 10:45", ("20270720", "1030")),
     ("2027-07-20 00:20", ("20270719", "2330"))],
)
def test_ultra_fcst_base(now, expected):
    assert ultra_fcst_base(at(now)) == expected


@pytest.mark.parametrize(
    "now, expected",
    [("2027-07-20 11:09", ("20270720", "0800")), ("2027-07-20 11:10", ("20270720", "1100")),
     ("2027-07-20 02:05", ("20270719", "2300")), ("2027-07-20 23:30", ("20270720", "2300"))],
)
def test_vilage_base(now, expected):
    assert vilage_base(at(now)) == expected


def response(items, total=None):
    return json.dumps(
        {
            "response": {
                "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
                "body": {"dataType": "JSON", "items": {"item": items}, "pageNo": 1, "numOfRows": 1000,
                         "totalCount": total if total is not None else len(items)},
            }
        }
    )


def fcst(date, time, **values):
    return [{"baseDate": "20270720", "baseTime": "0500", "category": k, "fcstDate": date, "fcstTime": time,
             "fcstValue": str(v), "nx": 55, "ny": 124} for k, v in values.items()]


class FakeApi:
    def __init__(self):
        self.calls = []

    def __call__(self, url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        op = urlparse(url).path.rsplit("/", 1)[-1]
        self.calls.append((op, query))
        if op == "getUltraSrtNcst":
            return response([
                {"baseDate": query["base_date"], "baseTime": query["base_time"], "category": c, "obsrValue": v,
                 "nx": 55, "ny": 124}
                for c, v in (("T1H", "33.1"), ("REH", "60"), ("WSD", "1.2"), ("RN1", "0"))
            ])
        if op == "getVilageFcst":
            items = fcst("20270720", "1100", TMP=31, REH=65, WSD=1.0, SKY=1, POP=0)
            items += fcst("20270720", "1200", TMP=32, REH=62, WSD=1.1, SKY=3)
            items += fcst("20270720", "1300", TMP=33, REH=60, WSD=1.3, SKY=3)
            return response(items)
        if op == "getUltraSrtFcst":
            return response(fcst("20270720", "1100", T1H=31.6, REH=63, WSD=0.9, SKY=1))
        raise AssertionError(op)


def test_provider_merges_short_and_ultra_forecasts():
    api = FakeApi()
    provider = KmaProvider(KmaClient("abc%2Bdef%3D%3D", fetch=api))
    now = at("2027-07-20 10:50")

    obs = provider.current(37.4563, 126.7052, now)
    assert (obs.temp, obs.humidity, obs.wind, obs.source) == (33.1, 60.0, 1.2, "observed")

    hourly = provider.hourly(37.4563, 126.7052, now, hours=3)
    assert [p.time.hour for p in hourly] == [11, 12]  # 10시 예보는 없고 13시는 3시간 밖
    assert hourly[0].temp == 31.6 and hourly[0].source == "ultra_forecast"
    assert hourly[1].temp == 32.0 and hourly[1].source == "forecast"

    # 격자 좌표와 디코딩된 서비스키로 호출
    op, query = api.calls[0]
    assert (query["nx"], query["ny"]) == ("55", "124")
    assert query["serviceKey"] == "abc+def=="
    assert query["dataType"] == "JSON"


def test_cache_avoids_repeat_calls():
    api = FakeApi()
    provider = KmaProvider(KmaClient("key", fetch=api))
    now = at("2027-07-20 10:50")
    provider.current(37.45, 126.70, now)
    provider.current(37.45, 126.70, now)
    assert len(api.calls) == 1


def test_pagination_collects_all_pages():
    pages = {
        "1": response(fcst("20270720", "1100", TMP=30, REH=60), total=4),
        "2": response(fcst("20270720", "1200", TMP=31, REH=60), total=4),
    }
    client = KmaClient("key", fetch=lambda url: pages[parse_qs(urlparse(url).query)["pageNo"][0]])
    assert len(client.items("getVilageFcst", "20270720", "0800", 55, 124)) == 4


def test_errors_are_reported():
    xml = "<OpenAPI_ServiceResponse><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
    with pytest.raises(WeatherError, match="JSON이 아닙니다"):
        KmaClient("key", fetch=lambda url: xml).items("getUltraSrtNcst", "20270720", "1000", 55, 124)

    nodata = json.dumps({"response": {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}}})
    with pytest.raises(WeatherError, match="03"):
        KmaClient("key", fetch=lambda url: nodata).items("getUltraSrtNcst", "20270720", "1000", 55, 124)

    with pytest.raises(WeatherError, match="서비스키"):
        KmaClient("")


def test_missing_values_are_skipped():
    from onswim.weather.kma import parse_forecast

    items = fcst("20270720", "1100", TMP=-999, REH=60) + fcst("20270720", "1200", TMP=30, REH=60)
    points = parse_forecast(items, "TMP", "forecast")
    assert [p.time.hour for p in points] == [12]
