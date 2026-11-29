import re
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from onswim.config import Settings
from onswim.engine import Engine
from onswim.notify import RecordingNotifier
from onswim.rules import load_ruleset
from onswim.store import connect
from onswim.timeutil import KST
from onswim.weather import DemoProvider

from conftest import login_as

NOW = datetime(2027, 7, 20, 11, 0, tzinfo=KST)


@pytest.fixture
def client():
    from onswim.web.app import create_app

    engine = Engine(connect(":memory:"), DemoProvider(daily_variation=False), load_ruleset(), RecordingNotifier())
    app = create_app(Settings(tick_minutes=0), engine=engine, clock=lambda: NOW)
    with TestClient(app) as c:
        c.engine = engine
        login_as(c, engine.conn)
        yield c


def make_site(client) -> int:
    r = client.post("/sites", data={"name": "테스트 현장", "lat": "37.4563", "lon": "126.7052",
                                    "site_type": "concrete"}, follow_redirects=False)
    assert r.status_code == 303
    return int(re.search(r"/sites/(\d+)", r.headers["location"]).group(1))


def test_full_flow(client):
    site_id = make_site(client)
    assert client.get("/").status_code == 200

    r = client.post(f"/sites/{site_id}/workers",
                    data={"name": "김반장", "phone": "010-1111-2222", "role": "foreman", "birth_year": "1970"})
    assert r.status_code == 200 and "추가했습니다" in r.text
    client.post(f"/sites/{site_id}/workers",
                data={"name": "박근로", "phone": "010-3333-4444", "birth_year": "1962", "language": "vi"})
    dup = client.post(f"/sites/{site_id}/workers", data={"name": "중복", "phone": "01033334444"})
    assert "이미 등록된" in dup.text

    page = client.get(f"/sites/{site_id}/workers").text
    token = re.search(r"/c/([\w-]+)", page).group(1)
    assert client.get(f"/c/{token}").status_code == 200
    assert "등록되지 않은" in client.post(f"/c/{token}", data={"phone": "010-9999-9999"}).text
    assert "출역 확인했습니다" in client.post(f"/c/{token}", data={"phone": "010 3333 4444"}).text

    r = client.post(f"/sites/{site_id}/measurements", data={"apparent_temp": "34.6", "by": "안전관리자"})
    assert "측정값을 기록했습니다" in r.text
    r = client.post(f"/sites/{site_id}/measurements", data={"apparent_temp": "abc"})
    assert "숫자가 아닙니다" in r.text

    r = client.post(f"/sites/{site_id}/tick")
    assert "지금 판정했습니다" in r.text

    dash = client.get(f"/sites/{site_id}")
    assert dash.status_code == 200
    for text in ("지금 우리 현장", "내일 작업 시간표", "현장 보정 체감온도", "오늘 출역 1명", "베트남어 1명"):
        assert text in dash.text

    r = client.post(f"/sites/{site_id}/rest/start", data={"by": "김반장"})
    assert "휴식을 시작했습니다" in r.text
    assert "이미 휴식 중" in client.post(f"/sites/{site_id}/rest/start").text
    assert "휴식을 마쳤습니다" in client.post(f"/sites/{site_id}/rest/end").text

    status = client.get(f"/api/sites/{site_id}/status").json()
    assert status["stage"]["level"] >= 2 and len(status["hourly"]) == 72
    assert status["correction"] != 1.5  # 측정값이 보정에 반영됨

    report = client.get(f"/sites/{site_id}/reports/2027-07-20")
    assert report.status_code == 200 and "측정 일지" in report.text
    assert client.get(f"/sites/{site_id}/reports/2027-07-20?format=pdf").content.startswith(b"%PDF")
    assert client.get(f"/sites/{site_id}/qr.svg").headers["content-type"].startswith("image/svg")
    assert client.engine.ledger.verify(site_id).ok


def test_void_from_dashboard(client):
    site_id = make_site(client)
    client.post(f"/sites/{site_id}/measurements", data={"apparent_temp": "34.6"})
    r = client.post(f"/sites/{site_id}/void", data={"seq": "1", "reason": "오입력"})
    assert "취소했습니다" in r.text
    assert "이미 취소된" in client.post(f"/sites/{site_id}/void", data={"seq": "1", "reason": "다시"}).text


def test_rejects_bad_input(client):
    r = client.post("/sites", data={"name": "해외", "lat": "51.5", "lon": "-0.1"})
    assert "국내 좌표" in r.text
    assert client.get("/sites/999").status_code == 404
    assert client.get("/c/nope").status_code == 404
    site_id = make_site(client)
    assert client.get(f"/sites/{site_id}/reports/2027-13-01").status_code == 400
