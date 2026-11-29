import hashlib
import hmac
import json
from datetime import date, datetime, time, timedelta, timezone

import pytest

from onswim.config import Settings
from onswim.engine import MAX_SEND_ATTEMPTS, Engine
from onswim.notify import (
    LogNotifier,
    OutgoingMessage,
    RecordingNotifier,
    RedirectNotifier,
    TEMPLATES,
    make_notifier,
    render,
    variables_of,
)
from onswim.notify_solapi import API_URL, BATCH_SIZE, SolapiNotifier, auth_header
from onswim.rules import load_ruleset
from onswim.simulate import seed_demo_site
from onswim.store import connect, list_workers
from onswim.timeutil import at_kst
from onswim.weather import DemoProvider

DAY = date(2027, 7, 20)


def test_every_template_renders_with_its_variables():
    for kind in TEMPLATES["ko"]:
        values = {name: "값" for name in variables_of(kind)}
        text = render(kind, values)
        assert "#{" not in text and text.startswith("[온쉼]")
    with pytest.raises(KeyError):
        render("rest_due", {"현장": "A"})  # 체감 빠짐
    assert render("rest_due", {"현장": "A", "체감": "34"}, language="vi").startswith("[온쉼] A")  # 한국어로 대체


def test_redirect_sends_everything_to_one_number_as_plain_text():
    inner = RecordingNotifier()
    notifier = RedirectNotifier(inner, "010-9999-0000")
    notifier.send_many([OutgoingMessage("01012345678", "본문", "rest_due", {"현장": "A"})])
    sent = inner.sent[0]
    assert sent.to == "010-9999-0000" and sent.plain
    assert sent.text == "[시험 발송 · 원래 수신 010-****-5678] 본문"


def test_make_notifier_from_settings():
    assert isinstance(make_notifier(Settings()), LogNotifier)
    redirected = make_notifier(Settings(notify_redirect_to="01000000000"))
    assert isinstance(redirected, RedirectNotifier)
    with pytest.raises(ValueError, match="발신번호"):
        make_notifier(Settings(notifier="solapi", solapi_api_key="k", solapi_api_secret="s"))
    with pytest.raises(ValueError, match="카카오 채널"):
        make_notifier(Settings(notifier="solapi", solapi_api_key="k", solapi_api_secret="s",
                               solapi_sender="0212345678", alimtalk_templates={"rest_due": "T1"}))


# --------------------------------------------------------------------- SOLAPI


class FakeSolapi:
    def __init__(self, status=200, fail_index=(), raise_exc=None):
        self.requests = []
        self.status = status
        self.fail_index = set(fail_index)
        self.raise_exc = raise_exc

    def __call__(self, url, headers, body):
        if self.raise_exc:
            raise self.raise_exc
        payload = json.loads(body)
        self.requests.append((url, headers, payload))
        if self.status >= 400:
            return self.status, json.dumps({"errorCode": "InvalidApiKey", "errorMessage": "유효하지 않은 API Key"})
        failed = [
            {"to": m["to"], "from": m["from"], "type": "SMS", "statusCode": "1062",
             "statusMessage": "수신번호 형식 오류", "messageId": "M" + m["customFields"]["index"], "accountId": "A", "country": "82",
             "customFields": m["customFields"]}
            for m in payload["messages"]
            if int(m["customFields"]["index"]) in self.fail_index
        ]
        return 200, json.dumps({"failedMessageList": failed, "groupInfo": {"groupId": "G123"}})


def solapi(post, **kwargs):
    fixed = datetime(2027, 7, 20, 1, 0, tzinfo=timezone.utc)
    return SolapiNotifier("KEY", "SECRET", "02-1234-5678", post=post, clock=lambda: fixed, **kwargs)


def msg(to="010-1111-2222", kind="rest_due"):
    variables = {"현장": "A현장", "체감": "34"}
    return OutgoingMessage(to, render(kind, variables), kind, variables)


def test_auth_header_matches_sdk_scheme():
    header = auth_header("KEY", "SECRET", "2027-07-20T01:00:00+00:00", "abc")
    expected = hmac.new(b"SECRET", b"2027-07-20T01:00:00+00:00abc", hashlib.sha256).hexdigest()
    assert header == f"HMAC-SHA256 ApiKey=KEY, Date=2027-07-20T01:00:00+00:00, salt=abc, signature={expected}"


def test_sms_payload_and_success():
    fake = FakeSolapi()
    results = solapi(fake).send_many([msg(), msg("010-3333-4444")])
    assert all(r.ok and r.message_id == "G123" for r in results)
    url, headers, payload = fake.requests[0]
    assert url == API_URL
    assert headers["Authorization"].startswith("HMAC-SHA256 ApiKey=KEY, Date=2027-07-20T01:00:00+00:00, salt=")
    first = payload["messages"][0]
    assert first["to"] == "01011112222" and first["from"] == "0212345678"
    assert first["text"].startswith("[온쉼] A현장 휴식 시간입니다")
    assert "kakaoOptions" not in first


def test_alimtalk_payload_uses_template_and_sms_fallback():
    fake = FakeSolapi()
    notifier = solapi(fake, pf_id="PF1", alimtalk_templates={"rest_due": "TPL1"})
    notifier.send_many([msg(), msg(kind="stop_end")])
    alimtalk, sms = fake.requests[0][2]["messages"]
    assert alimtalk["kakaoOptions"] == {
        "pfId": "PF1", "templateId": "TPL1", "variables": {"#{현장}": "A현장", "#{체감}": "34"}, "disableSms": False,
    }
    assert "text" not in alimtalk
    assert "kakaoOptions" not in sms and "text" in sms  # 템플릿이 없는 종류는 문자


def test_partial_failures_map_back_by_index():
    results = solapi(FakeSolapi(fail_index={1})).send_many([msg(), msg("010-0000"), msg("010-5555-6666")])
    assert [r.ok for r in results] == [True, False, True]
    assert results[1].error == "1062 수신번호 형식 오류"


def test_http_and_connection_errors_fail_every_message():
    results = solapi(FakeSolapi(status=401)).send_many([msg(), msg()])
    assert [r.ok for r in results] == [False, False]
    assert results[0].error == "InvalidApiKey: 유효하지 않은 API Key"
    results = solapi(FakeSolapi(raise_exc=OSError("timed out"))).send_many([msg()])
    assert not results[0].ok and "연결 실패" in results[0].error


def test_large_sends_are_split_into_batches():
    fake = FakeSolapi(fail_index={BATCH_SIZE + 1})
    results = solapi(fake).send_many([msg(f"010-0000-{i:04d}") for i in range(BATCH_SIZE + 3)])
    assert len(fake.requests) == 2 and len(results) == BATCH_SIZE + 3
    assert [i for i, r in enumerate(results) if not r.ok] == [BATCH_SIZE + 1]


# ----------------------------------------------------------- 엔진 재시도


def test_failed_alerts_are_retried_up_to_limit():
    conn = connect(":memory:")
    notifier = RecordingNotifier()
    engine = Engine(conn, DemoProvider(daily_variation=False), load_ruleset(), notifier)
    site = seed_demo_site(conn, DAY)
    foreman = next(w for w in list_workers(conn, site.id) if w.role == "foreman")
    notifier.fail_to = {foreman.phone}

    start = at_kst(DAY, time(7))
    for step in range(0, 6):
        engine.tick(site, start + timedelta(hours=1, minutes=10 * step))  # 08:00부터 예방조치 단계
    caution = [e for e in engine.ledger.events(site.id) if e.kind == "alert" and e.payload["alert"] == "caution"
               and e.payload["worker_id"] == foreman.id]
    assert [e.payload["ok"] for e in caution] == [False] * MAX_SEND_ATTEMPTS
    assert [e.dedupe_key.rsplit(":", 1)[1] for e in caution] == ["fail1", "fail2", "fail3"]

    # 번호를 고치면(실패 해제) 다음 새 알림은 정상 발송
    notifier.fail_to = set()
    test = engine.send_test(site, foreman, start + timedelta(hours=3))
    assert test.payload["ok"]


def test_notifier_exception_does_not_stop_tick():
    class Broken:
        channel = "broken"

        def send_many(self, messages):
            raise RuntimeError("down")

    conn = connect(":memory:")
    engine = Engine(conn, DemoProvider(daily_variation=False), load_ruleset(), Broken())
    site = seed_demo_site(conn, DAY)
    written = engine.tick(site, at_kst(DAY, time(8)))
    alerts = [e for e in written if e.kind == "alert"]
    assert alerts and all(not e.payload["ok"] and e.payload["error"] == "down" for e in alerts)
