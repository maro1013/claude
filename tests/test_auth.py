import re
from datetime import date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

from onswim import auth
from onswim.config import Settings
from onswim.engine import Engine
from onswim.notify import RecordingNotifier
from onswim.rules import load_ruleset
from onswim.simulate import seed_demo_site
from onswim.store import add_worker, connect, create_site
from onswim.timeutil import KST, at_kst, now_kst
from onswim.weather import DemoProvider

from conftest import PASSWORD, login_as

DAY = date(2027, 7, 20)


# ------------------------------------------------------------------ 모듈


def test_password_hash_roundtrip_and_policy():
    stored = auth.hash_password(PASSWORD)
    assert stored.startswith("scrypt$") and PASSWORD not in stored
    assert auth.verify_password(PASSWORD, stored)
    assert not auth.verify_password(PASSWORD + "x", stored)
    assert not auth.verify_password(PASSWORD, "garbage")
    assert auth.hash_password(PASSWORD) != stored  # salt
    with pytest.raises(auth.AuthError, match="10자"):
        auth.check_password_policy("short")
    with pytest.raises(auth.AuthError, match="아이디"):
        auth.check_password_policy("manager-kim", login="Manager-Kim")


def test_authenticate_and_lockout():
    conn = connect(":memory:")
    auth.create_user(conn, "kim", "김안전", PASSWORD)
    throttle = auth.LoginThrottle(max_failures=3)
    assert auth.authenticate(conn, "KIM", PASSWORD, throttle).login == "kim"  # 대소문자 무시
    with pytest.raises(auth.AuthError, match="맞지 않습니다"):
        auth.authenticate(conn, "nobody", PASSWORD, throttle)
    for _ in range(3):
        with pytest.raises(auth.AuthError):
            auth.authenticate(conn, "kim", "wrong-password!", throttle)
    with pytest.raises(auth.AuthError, match="잠시 막혔습니다"):
        auth.authenticate(conn, "kim", PASSWORD, throttle)  # 맞는 비밀번호도 잠금 동안은 거절
    with pytest.raises(auth.AuthError, match="이미 있는"):
        auth.create_user(conn, "Kim", "중복", PASSWORD)


def test_throttle_window_and_unlock():
    throttle = auth.LoginThrottle(max_failures=2, window_seconds=60, lock_seconds=100)
    throttle.fail("a", now=0)
    throttle.fail("a", now=61)  # 첫 실패는 창 밖
    assert not throttle.locked("a", now=61)
    throttle.fail("a", now=62)
    assert throttle.locked("a", now=100) and not throttle.locked("a", now=163)


def test_sessions_expire_and_are_revoked():
    conn = connect(":memory:")
    user = auth.create_user(conn, "kim", "김안전", PASSWORD)
    now = now_kst()
    session = auth.create_session(conn, user, hours=12, now=now)
    stored = conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
    assert stored != session.token  # 토큰 원문은 저장하지 않음
    assert auth.load_session(conn, session.token, now=now + timedelta(hours=1)).user.id == user.id
    assert auth.load_session(conn, session.token, now=now + timedelta(hours=13)) is None
    assert auth.load_session(conn, "made-up-token") is None

    s2 = auth.create_session(conn, user, hours=12)
    auth.set_password(conn, user.id, "another-password-1")
    assert auth.load_session(conn, s2.token) is None  # 비밀번호를 바꾸면 세션이 끊김
    s3 = auth.create_session(conn, user, hours=12)
    auth.set_active(conn, user.id, False)
    assert auth.load_session(conn, s3.token) is None


def test_site_membership():
    conn = connect(":memory:")
    a = create_site(conn, "A현장", 37.45, 126.70)
    b = create_site(conn, "B현장", 35.18, 129.07)
    admin = auth.create_user(conn, "boss", "본사", PASSWORD, role="admin")
    kim = auth.create_user(conn, "kim", "김안전", PASSWORD)
    auth.set_memberships(conn, kim.id, {a.id})
    assert auth.site_ids_for(conn, admin) is None and auth.can_access_site(conn, admin, b.id)
    assert auth.site_ids_for(conn, kim) == {a.id}
    assert auth.can_access_site(conn, kim, a.id) and not auth.can_access_site(conn, kim, b.id)


# --------------------------------------------------------------------- 웹


@pytest.fixture
def setup():
    from onswim.web.app import create_app

    engine = Engine(connect(":memory:"), DemoProvider(daily_variation=False), load_ruleset(), RecordingNotifier())
    site_a = seed_demo_site(engine.conn, DAY, name="A현장")
    site_b = create_site(engine.conn, "B현장", 35.18, 129.07)
    worker_b = add_worker(engine.conn, site_b.id, "B근로자", "010-7777-0000")
    app = create_app(Settings(tick_minutes=0), engine=engine, clock=lambda: at_kst(DAY, time(11)))
    return TestClient(app), engine, site_a, site_b, worker_b


def test_pages_require_login_but_public_pages_do_not(setup):
    client, engine, site_a, *_ = setup
    r = client.get(f"/sites/{site_a.id}?x=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/login?next=/sites/{site_a.id}%3Fx%3D1"
    assert client.get(f"/api/sites/{site_a.id}/status").status_code == 401
    assert client.post("/sites", data={"name": "x"}, follow_redirects=False).headers["location"] == "/login"
    assert client.get(f"/c/{site_a.checkin_token}").status_code == 200
    assert client.get(f"/e/{site_a.checkin_token}").status_code == 200
    assert client.get("/healthz").json() == {"ok": True}
    assert "아직 계정이 없습니다" in client.get("/login").text


def test_login_cookie_csrf_and_logout(setup):
    client, engine, site_a, *_ = setup
    auth.create_user(engine.conn, "kim", "김안전", PASSWORD, role="admin", must_change_password=False)

    bad = client.post("/login", data={"login": "kim", "password": "nope-nope-nope"})
    assert bad.status_code == 401 and "맞지 않습니다" in bad.text

    r = client.post("/login", data={"login": "kim", "password": PASSWORD, "next": "//evil.example"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"  # 다른 사이트로 넘기지 않음
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie

    page = client.get("/")
    assert page.headers["x-frame-options"] == "DENY" and page.headers["referrer-policy"] == "same-origin"
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    # CSRF 토큰이 없거나 틀리면 거절
    form = {"name": "새 현장", "lat": "37.5", "lon": "127.0"}
    assert client.post("/sites", data=form).status_code == 403
    assert client.post("/sites", data={**form, "csrf": "wrong"}).status_code == 403
    assert client.post("/sites", data={**form, "csrf": csrf}, follow_redirects=False).status_code == 303

    client.post("/logout", data={"csrf": csrf})
    assert client.get("/", follow_redirects=False).status_code == 303


def test_new_user_must_change_temporary_password(setup):
    client, engine, site_a, *_ = setup
    login_as(client, engine.conn)
    created = client.post("/admin/users", data={"login": "kim", "name": "김안전", "role": "manager"})
    temp = re.search(r'class="secret">([^<]+)<', created.text).group(1)
    assert "kim" in created.text and temp not in str(created.url)  # 주소에 남지 않음

    fresh = TestClient(client.app)
    r = fresh.post("/login", data={"login": "kim", "password": temp}, follow_redirects=False)
    assert r.headers["location"] == "/account/password"
    assert fresh.get("/", follow_redirects=False).headers["location"] == "/account/password"
    page = fresh.get("/account/password").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "서로 다릅니다" in fresh.post("/account/password", data={
        "csrf": csrf, "current": temp, "new": "new-password-123", "confirm": "different-123"}).text
    done = fresh.post("/account/password", data={
        "csrf": csrf, "current": temp, "new": "new-password-123", "confirm": "new-password-123"})
    assert "비밀번호를 바꿨습니다" in done.text
    assert fresh.get("/", follow_redirects=False).status_code == 200


def test_manager_sees_only_assigned_sites(setup):
    client, engine, site_a, site_b, worker_b = setup
    login_as(client, engine.conn, login="kim", role="manager", name="김안전", sites=[site_a.id])

    index = client.get("/").text
    assert "A현장" in index and "B현장" not in index
    assert client.get(f"/sites/{site_a.id}").status_code == 200
    for url in (f"/sites/{site_b.id}", f"/sites/{site_b.id}/workers", f"/sites/{site_b.id}/reports/2027-07-20",
                f"/api/sites/{site_b.id}/status"):
        assert client.get(url).status_code == 404, url
    assert client.post(f"/sites/{site_b.id}/tick").status_code == 404
    # 내 현장 주소에 다른 현장 근로자 id를 넣어도 막힘
    assert client.post(f"/sites/{site_a.id}/workers/{worker_b.id}/deactivate").status_code == 404
    assert client.post(f"/sites/{site_a.id}/workers/{worker_b.id}/test").status_code == 404
    assert client.get("/admin/users").status_code == 403

    # 새로 만든 현장은 만든 사람에게 배정됨
    r = client.post("/sites", data={"name": "C현장", "lat": "37.0", "lon": "127.0"}, follow_redirects=False)
    new_id = int(r.headers["location"].split("/")[2].split("?")[0])
    assert client.get(f"/sites/{new_id}").status_code == 200


def test_admin_assigns_sites_and_deactivates(setup):
    client, engine, site_a, site_b, _ = setup
    admin = login_as(client, engine.conn)
    kim = auth.create_user(engine.conn, "kim", "김안전", PASSWORD, must_change_password=False)
    client.post(f"/admin/users/{kim.id}/sites", data={"site_ids": [str(site_b.id), "999"]})
    assert auth.site_ids_for(engine.conn, kim) == {site_b.id}  # 없는 현장 id는 무시
    assert "내 계정은 끌 수 없습니다" in client.post(f"/admin/users/{admin.id}/active", data={"active": "0"}).text
    client.post(f"/admin/users/{kim.id}/active", data={"active": "0"})
    assert not auth.get_user(engine.conn, kim.id).active
    with pytest.raises(auth.AuthError):
        auth.authenticate(engine.conn, "kim", PASSWORD, auth.LoginThrottle())


def test_recorder_defaults_to_logged_in_user(setup):
    client, engine, site_a, *_ = setup
    login_as(client, engine.conn, name="박관리")
    client.post(f"/sites/{site_a.id}/measurements", data={"apparent_temp": "34.0"})
    client.post(f"/sites/{site_a.id}/measurements", data={"apparent_temp": "34.5", "by": "대리 입력"})
    by = [e.payload["by"] for e in engine.ledger.events(site_a.id, kinds=["measurement"])]
    assert by == ["박관리", "대리 입력"]


def test_create_user_cli(tmp_path, monkeypatch, capsys):
    import io

    from onswim.cli import main

    db = tmp_path / "t.db"
    monkeypatch.setenv("ONSWIM_DB", str(db))
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert main(["create-user", "--login", "boss", "--name", "본사", "--role", "admin", "--password-stdin"]) == 0
    assert "관리자 계정을 만들었습니다" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert main(["create-user", "--login", "x", "--name", "x", "--password-stdin"]) == 1
    conn = connect(db)
    assert auth.authenticate(conn, "boss", PASSWORD, auth.LoginThrottle()).is_admin
