import json
import re
from datetime import date, datetime, time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from onswim.config import Settings
from onswim.emergency import (
    DemoErProvider,
    EmergencyRoom,
    ErError,
    NemcProvider,
    distance_km,
    parse_items,
    recommend,
    sms_119_body,
    triage,
)
from onswim.engine import Engine
from onswim.notify import RecordingNotifier
from onswim.report import build_report
from onswim.rules import load_ruleset
from onswim.simulate import run, seed_demo_site
from onswim.store import connect
from onswim.timeutil import KST, at_kst
from onswim.weather import DemoProvider

from conftest import login_as

DAY = date(2027, 7, 20)


def test_triage_red_flags_call_119():
    assert triage(["dizzy", "unconscious"]).level == "call119"
    watch = triage(["dizzy", "cramps"])
    assert watch.level == "watch" and "1시간" in " ".join(watch.steps)
    with pytest.raises(ValueError):
        triage([])
    with pytest.raises(ValueError, match="알 수 없는"):
        triage(["sneeze"])


def test_sms_body_has_location_and_symptoms():
    body = sms_119_body("A현장", "인천 남동구", 37.45631, 126.70521, ["dizzy"])
    assert "A현장 인천 남동구" in body and "위도 37.45631" in body and "어지러움" in body


def test_distance_and_recommendation():
    assert distance_km(37.5665, 126.978, 37.4563, 126.7052) == pytest.approx(27.2, abs=0.5)
    rooms = [
        EmergencyRoom("a", "가까움·병상없음", "", None, 0, 0, 1.0, 0),
        EmergencyRoom("b", "중간·병상있음", "", None, 0, 0, 2.0, 3),
        EmergencyRoom("c", "멀리·병상있음", "", None, 0, 0, 5.0, 8),
    ]
    assert recommend(rooms).hpid == "b"
    assert recommend(rooms[:1]).hpid == "a"
    assert recommend([]) is None


XML_LOCATIONS = """<?xml version="1.0" encoding="UTF-8"?>
<response><header><resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>
<body><items>
<item><hpid>A1</hpid><dutyName>먼병원</dutyName><dutyAddr>인천광역시 남동구 어딘가 1</dutyAddr>
  <dutyTel1>032-000-0001</dutyTel1><latitude>37.50</latitude><longitude>126.75</longitude><distance>9.9</distance></item>
<item><hpid>A2</hpid><dutyName>가까운병원</dutyName><dutyAddr>인천광역시 남동구 어딘가 2</dutyAddr>
  <dutyTel3>032-000-0119</dutyTel3><wgs84Lat>37.46</wgs84Lat><wgs84Lon>126.71</wgs84Lon></item>
<item><hpid>A3</hpid><dutyName>좌표없음</dutyName><dutyAddr>인천광역시 연수구</dutyAddr></item>
</items><numOfRows>20</numOfRows><pageNo>1</pageNo><totalCount>3</totalCount></body></response>"""

JSON_BEDS = json.dumps({"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                                     "body": {"items": {"item": [{"hpid": "A1", "hvec": 5, "hvidate": "20270720152000"},
                                                                 {"hpid": "A2", "hvec": -2}]},
                                              "totalCount": 2}}})


def test_parse_items_xml_json_and_errors():
    assert [r["hpid"] for r in parse_items(XML_LOCATIONS)] == ["A1", "A2", "A3"]
    assert parse_items(JSON_BEDS)[1] == {"hpid": "A2", "hvec": "-2"}
    single = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": {"hpid": "X"}}}}})
    assert parse_items(single) == [{"hpid": "X"}]
    empty = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": "", "totalCount": 0}}})
    assert parse_items(empty) == []
    with pytest.raises(ErError, match="SERVICE_KEY"):
        parse_items("<OpenAPI_ServiceResponse><cmmMsgHeader><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR"
                    "</returnAuthMsg><returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
    with pytest.raises(ErError):
        parse_items("not xml")


def test_nemc_provider_joins_locations_and_beds():
    calls = []

    def fetch(url):
        op = urlparse(url).path.rsplit("/", 1)[-1]
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        calls.append((op, query))
        return XML_LOCATIONS if op == "getEgytLcinfoInqire" else JSON_BEDS

    provider = NemcProvider("k%2Bey", fetch=fetch)
    rooms = provider.nearby(37.4563, 126.7052, limit=5)
    assert [r.hpid for r in rooms] == ["A2", "A1"]  # 좌표 없는 곳은 빼고 가까운 순
    assert rooms[0].phone == "032-000-0119" and rooms[0].beds == -2 and not rooms[0].has_beds
    assert rooms[1].beds == 5 and rooms[1].beds_updated == "20270720152000"
    assert recommend(rooms).hpid == "A1"
    loc = calls[0][1]
    assert (loc["WGS84_LON"], loc["WGS84_LAT"], loc["serviceKey"]) == ("126.7052", "37.4563", "k+ey")
    assert calls[1][1]["STAGE1"] == "인천광역시" and calls[1][1]["STAGE2"] == "남동구"
    provider.nearby(37.4563, 126.7052, limit=5)
    assert len(calls) == 2  # 캐시


def test_nemc_provider_survives_bed_lookup_failure():
    def fetch(url):
        if "getEgytLcinfoInqire" in url:
            return XML_LOCATIONS
        raise OSError("timeout")

    rooms = NemcProvider("key", fetch=fetch).nearby(37.4563, 126.7052)
    assert len(rooms) == 2 and all(r.beds is None for r in rooms)


def test_engine_records_emergency_and_alerts_leads():
    conn = connect(":memory:")
    notifier = RecordingNotifier()
    engine = Engine(conn, DemoProvider(daily_variation=False), load_ruleset(), notifier)
    site = seed_demo_site(conn, DAY)
    now = at_kst(DAY, time(15, 20))
    event, result = engine.record_emergency(site, now, ["unconscious"], by="반장 김")
    assert result.level == "call119"
    # 건강정보를 남기지 않음: 증상·이름 없이 안내 종류와 기록자만
    assert event.payload == {"advice": "call119", "advice_label": "위급 신호 있음 · 119 신고 안내", "by": "반장 김"}
    assert len(notifier.sent) == 2 and "위급 신호 있음" in notifier.sent[0].text
    assert "의식" not in notifier.sent[0].text
    engine.record_emergency_outcome(site, now, event.seq, "transported")
    with pytest.raises(ValueError, match="이미"):
        engine.record_emergency_outcome(site, now, event.seq, "recovered")
    with pytest.raises(ValueError):
        engine.record_emergency_outcome(site, now, 1, "recovered")  # 응급 기록이 아님


def test_simulated_report_has_emergency():
    sim = run(DAY)
    report = build_report(sim.engine, sim.site, DAY, now=at_kst(DAY, time(18, 30)))
    [row] = report.emergencies
    assert (row.time.strftime("%H:%M"), row.advice_label, row.outcome) == ("15:20", "위급 신호 없음 · 휴식·관찰 안내", "병원 진료")
    assert sim.engine.ledger.verify(sim.site.id).ok


# --------------------------------------------------------------------- 웹


class FailingEr:
    name = "nemc"

    def nearby(self, lat, lon, limit=5):
        raise ErError("network down")


@pytest.fixture
def app_factory():
    from onswim.web.app import create_app

    def make(er_provider=None):
        engine = Engine(connect(":memory:"), DemoProvider(daily_variation=False), load_ruleset(), RecordingNotifier())
        site = seed_demo_site(engine.conn, DAY)
        app = create_app(Settings(tick_minutes=0), engine=engine, clock=lambda: at_kst(DAY, time(15, 20)),
                         er_provider=er_provider or DemoErProvider())
        client = TestClient(app)
        login_as(client, engine.conn)
        return client, engine, site

    return make


def test_emergency_page_flow(app_factory):
    client, engine, site = app_factory()
    with client:
        page = client.get(f"/e/{site.checkin_token}").text
        assert 'href="tel:119"' in page and "sms:119?&amp;body=" in page and "위급 신호" in page

        assert "증상을 하나 이상" in client.post(f"/e/{site.checkin_token}", data={}).text

        result = client.post(f"/e/{site.checkin_token}",
                             data={"symptoms": ["dizzy", "hot_dry_skin"], "by": "반장 김"})
        assert "위급 신호가 있습니다 · 지금 119에 신고하세요" in result.text
        assert "열사병" not in result.text  # 질환명을 판정하지 않음
        assert "데모 지역응급의료센터 B (가상)" in result.text and "병상 있는 가장 가까운 곳" in result.text
        assert "map.kakao.com/link/to/" in result.text

        seq = re.search(r"/e/[\w-]+/(\d+)/outcome", result.text).group(1)
        done = client.post(f"/e/{site.checkin_token}/{seq}/outcome", data={"outcome": "transported", "by": "반장 김"})
        assert "결과를 기록했습니다: 119 이송" in done.text

        dash = client.get(f"/sites/{site.id}").text
        assert "응급 버튼" in dash and "위급 신호 있음 · 119 신고 안내" in dash
        assert client.get(f"/e/nope").status_code == 404


def test_emergency_page_works_when_er_lookup_fails(app_factory):
    client, engine, site = app_factory(FailingEr())
    with client:
        result = client.post(f"/e/{site.checkin_token}", data={"symptoms": ["seizure"]})
        assert result.status_code == 200
        assert "응급실 정보를 가져오지 못했습니다" in result.text and 'href="tel:119"' in result.text
        assert [e.kind for e in engine.ledger.events(site.id)][-1] == "alert"  # 기록과 알림은 남음


def test_worker_test_message(app_factory):
    client, engine, site = app_factory()
    with client:
        r = client.post(f"/sites/{site.id}/workers/1/test")
        assert "테스트 메시지를 보냈습니다" in r.text
        engine.notifier.fail_to = {"01010000001"}
        r = client.post(f"/sites/{site.id}/workers/1/test")
        assert "발송 실패: 수신 거부" in r.text
