import re

from onswim import auth

PASSWORD = "correct-horse-battery"


def login_as(client, conn, login="admin", role="admin", name="테스트 관리자", sites=()):
    """계정을 만들고 로그인한 뒤, 이후 요청에 CSRF 토큰 헤더가 붙게 합니다."""
    user = auth.create_user(conn, login, name, PASSWORD, role=role, must_change_password=False)
    for site_id in sites:
        auth.add_member(conn, site_id, user.id)
    r = client.post("/login", data={"login": login, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303, r.text
    page = client.get("/").text
    client.headers["x-csrf-token"] = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    return user
