"""관리자 웹과 근로자 출역 체크인 페이지 (FastAPI)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import auth
from ..config import Settings
from ..correction import SITE_TYPES, site_type_label
from ..emergency import OUTCOMES, RED_FLAGS, WATCH, ErProvider, make_er_provider, recommend, sms_119_body
from ..engine import Engine
from ..notify import Notifier, make_notifier
from ..report import ALERT_LABELS, LANGUAGE_LABELS, build_report, hm, render_html, render_pdf
from ..rules import load_ruleset
from ..store import (
    add_worker,
    connect,
    create_site,
    find_worker_by_phone,
    get_site,
    get_site_by_token,
    get_worker,
    list_sites,
    list_workers,
    mask_phone,
    set_worker_active,
    worker_names,
)
from ..timeutil import now_kst
from ..weather import WeatherError, make_provider
from .charts import LEVEL_ROLE, forecast_chart, slot_view

log = logging.getLogger("onswim.web")
HERE = Path(__file__).parent

SESSION_COOKIE = "onswim_session"
# 로그인 없이 여는 경로: 근로자 출역 체크인(/c/), 응급 버튼(/e/)은 현장 토큰 주소로 보호
PUBLIC_PREFIXES = ("/c/", "/e/", "/static/")
PUBLIC_PATHS = {"/login", "/healthz"}


class LoginRequired(Exception):
    def __init__(self, location: str):
        self.location = location


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
    clock: Callable[[], datetime] = now_kst,
    notifier: Notifier | None = None,
    er_provider: ErProvider | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    er_provider = er_provider or make_er_provider(settings.er, settings.kma_service_key)
    if engine is None:
        conn = connect(settings.db_path)
        provider = make_provider(settings.weather, settings.kma_service_key)
        engine = Engine(conn, provider, load_ruleset(settings.ruleset), notifier or make_notifier(settings))
    lock = threading.Lock()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if settings.tick_minutes > 0:
            task = asyncio.create_task(_ticker(engine, lock, clock, settings.tick_minutes))
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    throttle = auth.LoginThrottle()

    async def guard(request: Request) -> None:
        """로그인·CSRF·현장 권한을 모든 경로에서 확인합니다(공개 경로 제외)."""
        path = request.url.path
        request.state.session = None
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return
        with lock:
            session = auth.load_session(engine.conn, request.cookies.get(SESSION_COOKIE))
        if session is None:
            if path.startswith("/api/"):
                raise HTTPException(401, "로그인이 필요합니다.")
            target = path + (f"?{request.url.query}" if request.url.query else "")
            raise LoginRequired(f"/login?next={quote(target)}" if request.method == "GET" else "/login")
        request.state.session = session
        if request.method not in ("GET", "HEAD"):
            token = request.headers.get("x-csrf-token")
            if token is None:
                token = (await request.form()).get("csrf")
            if not token or not hmac.compare_digest(str(token), session.csrf):
                raise HTTPException(403, "요청을 확인할 수 없습니다. 페이지를 새로 고친 뒤 다시 시도하세요.")
        if session.user.must_change_password and path not in ("/account/password", "/logout"):
            raise LoginRequired("/account/password")
        if path.startswith("/admin") and not session.user.is_admin:
            raise HTTPException(403, "관리자만 볼 수 있습니다.")
        site_id = request.path_params.get("site_id")
        if site_id is not None:
            with lock:
                allowed = auth.can_access_site(engine.conn, session.user, int(site_id))
            if not allowed:
                raise HTTPException(404, "현장을 찾을 수 없습니다.")

    app = FastAPI(title="온쉼", lifespan=lifespan, dependencies=[Depends(guard)])
    app.state.engine = engine
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters["hm"] = hm
    env.filters["clock"] = lambda t: t.strftime("%H:%M") if t else "—"
    env.filters["mask"] = mask_phone
    env.globals.update(
        LEVEL_ROLE=LEVEL_ROLE,
        SITE_TYPES=SITE_TYPES,
        ALERT_LABELS=ALERT_LABELS,
        LANGUAGE_LABELS=LANGUAGE_LABELS,
        site_type_label=site_type_label,
        slot_view=slot_view,
        weather_mode=settings.weather,
    )

    def page(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
        session = getattr(request.state, "session", None)
        context.setdefault("msg", request.query_params.get("msg"))
        context.setdefault("err", request.query_params.get("err"))
        context.setdefault("current_user", session.user if session else None)
        context.setdefault("csrf", session.csrf if session else "")
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    def current_user(request: Request) -> auth.User:
        return request.state.session.user

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        return RedirectResponse(exc.location, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/") or exc.status_code < 400:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        return page(request, "error.html", status_code=exc.status_code, code=exc.status_code, detail=exc.detail)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def back(site_id: int, msg: str | None = None, err: str | None = None) -> RedirectResponse:
        url = f"/sites/{site_id}"
        if msg:
            url += f"?msg={quote(msg)}"
        elif err:
            url += f"?err={quote(err)}"
        return RedirectResponse(url, status_code=303)

    def site_or_404(site_id: int):
        try:
            return get_site(engine.conn, site_id)
        except KeyError:
            raise HTTPException(404, "현장을 찾을 수 없습니다.") from None

    def worker_of_site(site_id: int, worker_id: int):
        """다른 현장의 근로자 id로는 접근하지 못하게 합니다."""
        try:
            worker = get_worker(engine.conn, worker_id)
        except KeyError:
            raise HTTPException(404, "근로자를 찾을 수 없습니다.") from None
        if worker.site_id != site_id:
            raise HTTPException(404, "근로자를 찾을 수 없습니다.")
        return worker

    def checkin_url(request: Request, token: str) -> str:
        base = settings.public_url or str(request.base_url).rstrip("/")
        return f"{base}/c/{token}"

    def emergency_url(request: Request, token: str) -> str:
        base = settings.public_url or str(request.base_url).rstrip("/")
        return f"{base}/e/{token}"

    # ---------------------------------------------------------------- 로그인

    def safe_next(target: str | None) -> str:
        # 다른 사이트로 넘어가는 주소(//evil.com, https://…)는 받지 않습니다
        if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
            return "/"
        return target

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        with lock:
            session = auth.load_session(engine.conn, request.cookies.get(SESSION_COOKIE))
            no_users = auth.count_users(engine.conn) == 0
        if session is not None:
            return RedirectResponse(safe_next(next), 303)
        return page(request, "login.html", next=safe_next(next), no_users=no_users)

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, login: str = Form(""), password: str = Form(""), next: str = Form("/")):
        with lock:
            try:
                user = auth.authenticate(engine.conn, login, password, throttle)
            except auth.AuthError as exc:
                return page(request, "login.html", status_code=401, next=safe_next(next), err=str(exc),
                            login_value=login, no_users=False)
            session = auth.create_session(engine.conn, user, settings.session_hours)
        target = "/account/password" if user.must_change_password else safe_next(next)
        response = RedirectResponse(target, 303)
        response.set_cookie(
            SESSION_COOKIE,
            session.token,
            max_age=int(settings.session_hours * 3600),
            httponly=True,
            secure=settings.secure_cookie,
            samesite="lax",
        )
        return response

    @app.post("/logout")
    def logout(request: Request):
        with lock:
            auth.delete_session(engine.conn, request.cookies.get(SESSION_COOKIE))
        response = RedirectResponse("/login", 303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.get("/account/password", response_class=HTMLResponse)
    def password_form(request: Request):
        return page(request, "password.html", forced=current_user(request).must_change_password)

    @app.post("/account/password", response_class=HTMLResponse)
    def change_password(
        request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form("")
    ):
        user = current_user(request)
        if new != confirm:
            return page(request, "password.html", status_code=400, forced=user.must_change_password,
                        err="새 비밀번호 두 칸이 서로 다릅니다.")
        with lock:
            try:
                auth.change_own_password(engine.conn, user.id, current, new)
            except auth.AuthError as exc:
                return page(request, "password.html", status_code=400, forced=user.must_change_password, err=str(exc))
            # 비밀번호를 바꾸면 모든 세션이 끊기므로 이 기기에는 새 세션을 줍니다
            session = auth.create_session(engine.conn, auth.get_user(engine.conn, user.id), settings.session_hours)
        response = RedirectResponse(f"/?msg={quote('비밀번호를 바꿨습니다.')}", 303)
        response.set_cookie(SESSION_COOKIE, session.token, max_age=int(settings.session_hours * 3600),
                            httponly=True, secure=settings.secure_cookie, samesite="lax")
        return response

    # ------------------------------------------------------------ 사용자 관리

    def users_page(request: Request, status_code: int = 200, **context) -> HTMLResponse:
        with lock:
            users = auth.list_users(engine.conn)
            sites = list_sites(engine.conn)
            members = {u.id: auth.site_ids_for(engine.conn, u) or set() for u in users}
        return page(request, "users.html", status_code=status_code, users=users, sites=sites,
                    members=members, roles=auth.ROLES, **context)

    @app.get("/admin/users", response_class=HTMLResponse)
    def users(request: Request):
        return users_page(request)

    @app.post("/admin/users", response_class=HTMLResponse)
    def new_user(request: Request, login: str = Form(""), name: str = Form(""), role: str = Form("manager")):
        temp = auth.temporary_password()
        with lock:
            try:
                user = auth.create_user(engine.conn, login, name, temp, role=role, must_change_password=True)
            except auth.AuthError as exc:
                return users_page(request, status_code=400, err=str(exc))
        # 임시 비밀번호는 주소나 기록에 남지 않게 이 화면에서 한 번만 보여줍니다
        return users_page(request, issued=(user, temp), msg=f"{user.name} 님 계정을 만들었습니다.")

    @app.post("/admin/users/{user_id}/reset", response_class=HTMLResponse)
    def reset_password(request: Request, user_id: int):
        temp = auth.temporary_password()
        with lock:
            try:
                user = auth.get_user(engine.conn, user_id)
            except KeyError:
                raise HTTPException(404) from None
            auth.set_password(engine.conn, user_id, temp, must_change=True)
        return users_page(request, issued=(user, temp), msg=f"{user.name} 님 비밀번호를 초기화했습니다.")

    @app.post("/admin/users/{user_id}/active")
    def toggle_user(request: Request, user_id: int, active: str = Form("0")):
        if user_id == current_user(request).id:
            return RedirectResponse(f"/admin/users?err={quote('내 계정은 끌 수 없습니다.')}", 303)
        with lock:
            auth.set_active(engine.conn, user_id, active == "1")
        return RedirectResponse(f"/admin/users?msg={quote('계정 상태를 바꿨습니다.')}", 303)

    @app.post("/admin/users/{user_id}/sites")
    async def assign_sites(request: Request, user_id: int):
        form = await request.form()
        with lock:
            known = {s.id for s in list_sites(engine.conn)}
            chosen = {int(v) for v in form.getlist("site_ids") if str(v).isdigit() and int(v) in known}
            auth.set_memberships(engine.conn, user_id, chosen)
        return RedirectResponse(f"/admin/users?msg={quote('담당 현장을 저장했습니다.')}", 303)

    # ------------------------------------------------------------------ 현장

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        with lock:
            allowed = auth.site_ids_for(engine.conn, current_user(request))
            sites = [s for s in list_sites(engine.conn) if allowed is None or s.id in allowed]
        return page(request, "index.html", sites=sites)

    @app.post("/sites")
    def new_site(
        request: Request,
        name: str = Form(...),
        lat: float = Form(...),
        lon: float = Form(...),
        address: str = Form(""),
        site_type: str = Form("general"),
        work_start: str = Form("07:00"),
        work_end: str = Form("18:00"),
    ):
        if site_type not in SITE_TYPES:
            raise HTTPException(400, "알 수 없는 현장 유형입니다.")
        if not (33.0 <= lat <= 39.0 and 124.0 <= lon <= 132.0):
            return RedirectResponse(f"/?err={quote('국내 좌표(위도 33~39, 경도 124~132)를 입력하세요.')}", 303)
        with lock:
            site = create_site(engine.conn, name.strip(), lat, lon, address.strip(), site_type, work_start, work_end)
            auth.add_member(engine.conn, site.id, current_user(request).id)
        return back(site.id, msg="현장을 등록했습니다. 근로자를 추가하세요.")

    @app.get("/sites/{site_id}", response_class=HTMLResponse)
    def dashboard(request: Request, site_id: int):
        now = clock()
        with lock:
            site = site_or_404(site_id)
            try:
                status = engine.assess(site, now)
                weather_error = None
            except WeatherError as exc:
                status, weather_error = None, str(exc)
            state = engine.day_state(site, now.date())
            voided = engine.ledger.voided_seqs(site.id)
            today_events = [
                e for e in engine.ledger.events(site.id, work_date=now.date()) if e.kind not in ("alert", "checkin")
            ]
            alerts = engine.ledger.events(site.id, work_date=now.date(), kinds=["alert"])
            workers = list_workers(engine.conn, site.id)
            names = worker_names(engine.conn, site.id)
        chart = forecast_chart(status.hourly, engine.rules) if status else None
        return page(
            request,
            "site.html",
            site=site,
            now=now,
            status=status,
            state=state,
            chart=chart,
            weather_error=weather_error,
            rules=engine.rules,
            policy=engine.policy,
            events=list(reversed(today_events)),
            voided=voided,
            alerts=list(reversed(alerts))[:30],
            alert_count=len(alerts),
            worker_count=len([w for w in workers if w.role == "worker"]),
            names=names,
            checkin_link=checkin_url(request, site.checkin_token),
            emergency_link=emergency_url(request, site.checkin_token),
        )

    @app.get("/api/sites/{site_id}/status")
    def api_status(site_id: int):
        now = clock()
        with lock:
            site = site_or_404(site_id)
            try:
                s = engine.assess(site, now)
            except WeatherError as exc:
                raise HTTPException(502, str(exc)) from None
        return JSONResponse(
            {
                "site": {"id": site.id, "name": site.name},
                "now": now.isoformat(),
                "apparent_temp": round(s.apparent_temp, 1),
                "model_apparent_temp": round(s.model_apparent_temp, 1),
                "correction": s.correction.offset,
                "wbgt_estimate": round(s.wbgt, 1),
                "stage": {"level": s.requirement.stage.level, "name": s.requirement.stage.name},
                "rest_required": s.requirement.rest_required,
                "stop_required": s.requirement.stop_required,
                "stop_reason": s.requirement.stop_reason,
                "rest_timer": {
                    "active": s.timer.active,
                    "cycle_start": s.timer.cycle_start.isoformat() if s.timer.cycle_start else None,
                    "due": s.timer.due.isoformat() if s.timer.due else None,
                    "due_high_risk": s.timer.due_high_risk.isoformat() if s.timer.due_high_risk else None,
                },
                "tomorrow": list(s.tomorrow.summary),
                "hourly": [
                    {
                        "time": h.time.isoformat(),
                        "temp": h.temp,
                        "humidity": h.humidity,
                        "apparent_temp": round(h.apparent_temp, 1),
                        "wbgt_estimate": round(h.wbgt, 1),
                        "level": h.level,
                    }
                    for h in s.hourly
                ],
            }
        )

    # -------------------------------------------------------------- 관리자 입력

    def act(site_id: int, fn: Callable[[], object], ok: str) -> RedirectResponse:
        with lock:
            site_or_404(site_id)
            try:
                fn()
            except (ValueError, WeatherError) as exc:
                return back(site_id, err=str(exc))
        return back(site_id, msg=ok)

    @app.post("/sites/{site_id}/measurements")
    def add_measurement(
        request: Request,
        site_id: int,
        apparent_temp: str = Form(""),
        temp: str = Form(""),
        humidity: str = Form(""),
        by: str = Form(""),
        note: str = Form(""),
    ):
        def run():
            site = get_site(engine.conn, site_id)
            engine.record_measurement(
                site,
                clock(),
                apparent_temp=_num(apparent_temp),
                temp=_num(temp),
                humidity=_num(humidity),
                by=by.strip() or current_user(request).name,
                note=note.strip(),
            )

        return act(site_id, run, "측정값을 기록했습니다.")

    @app.post("/sites/{site_id}/rest/{action}")
    def rest(request: Request, site_id: int, action: str, by: str = Form("")):
        if action not in ("start", "end"):
            raise HTTPException(404)

        def run():
            site = get_site(engine.conn, site_id)
            who = by.strip() or current_user(request).name
            (engine.start_rest if action == "start" else engine.end_rest)(site, clock(), by=who)

        return act(site_id, run, "휴식을 시작했습니다." if action == "start" else "휴식을 마쳤습니다.")

    @app.post("/sites/{site_id}/stop/{action}")
    def stop(request: Request, site_id: int, action: str, by: str = Form(""), reason: str = Form("")):
        if action not in ("start", "end"):
            raise HTTPException(404)

        def run():
            site = get_site(engine.conn, site_id)
            who = by.strip() or current_user(request).name
            if action == "start":
                engine.start_stop(site, clock(), reason=reason.strip() or "관리자 판단", by=who)
            else:
                engine.end_stop(site, clock(), by=who)

        return act(site_id, run, "작업중지를 기록했습니다." if action == "start" else "작업 재개를 기록했습니다.")

    @app.post("/sites/{site_id}/void")
    def void(request: Request, site_id: int, seq: int = Form(...), reason: str = Form(""), by: str = Form("")):
        def run():
            who = by.strip() or current_user(request).name
            engine.void(get_site(engine.conn, site_id), clock(), seq, reason, by=who)

        return act(site_id, run, f"{seq}번 기록을 취소했습니다. 원래 기록은 이력에 남습니다.")

    @app.post("/sites/{site_id}/tick")
    def tick(site_id: int):
        with lock:
            site = site_or_404(site_id)
            try:
                written = engine.tick(site, clock())
            except WeatherError as exc:
                return back(site_id, err=str(exc))
        alerts = sum(1 for e in written if e.kind == "alert")
        return back(site_id, msg=f"지금 판정했습니다. 새 기록 {len(written)}건 (알림 {alerts}건).")

    # ---------------------------------------------------------------- 근로자

    @app.get("/sites/{site_id}/workers", response_class=HTMLResponse)
    def workers_page(request: Request, site_id: int):
        now = clock()
        with lock:
            site = site_or_404(site_id)
            workers = list_workers(engine.conn, site.id)
            state = engine.day_state(site, now.date())
            risks = {w.id: engine.risk(w, now.date()) for w in workers}
        return page(
            request,
            "workers.html",
            site=site,
            workers=workers,
            risks=risks,
            present=set(state.checked_in),
            today=now.date(),
            checkin_link=checkin_url(request, site.checkin_token),
        )

    @app.post("/sites/{site_id}/workers")
    def new_worker(
        site_id: int,
        name: str = Form(...),
        phone: str = Form(...),
        role: str = Form("worker"),
        birth_year: str = Form(""),
        language: str = Form("ko"),
        first_day: str = Form(""),
    ):
        if role not in ("worker", "foreman", "manager"):
            raise HTTPException(400)
        url = f"/sites/{site_id}/workers"
        with lock:
            site_or_404(site_id)
            try:
                add_worker(
                    engine.conn,
                    site_id,
                    name.strip(),
                    phone,
                    role=role,
                    birth_year=int(birth_year) if birth_year.strip() else None,
                    language=language,
                    first_day=date.fromisoformat(first_day) if first_day.strip() else None,
                )
            except Exception as exc:  # 중복 전화번호, 형식 오류
                if "UNIQUE" in str(exc):
                    return RedirectResponse(f"{url}?err={quote('이미 등록된 전화번호입니다.')}", 303)
                return RedirectResponse(f"{url}?err={quote('입력값을 확인하세요.')}", 303)
        return RedirectResponse(f"{url}?msg={quote(name.strip() + ' 님을 추가했습니다.')}", 303)

    @app.post("/sites/{site_id}/workers/{worker_id}/deactivate")
    def deactivate(site_id: int, worker_id: int):
        with lock:
            worker_of_site(site_id, worker_id)
            set_worker_active(engine.conn, worker_id, False)
        return RedirectResponse(f"/sites/{site_id}/workers?msg={quote('명단에서 뺐습니다.')}", 303)

    @app.post("/sites/{site_id}/workers/{worker_id}/test")
    def test_message(site_id: int, worker_id: int):
        url = f"/sites/{site_id}/workers"
        with lock:
            site = site_or_404(site_id)
            worker = worker_of_site(site_id, worker_id)
            event = engine.send_test(site, worker, clock())
        if event is not None and event.payload["ok"]:
            return RedirectResponse(f"{url}?msg={quote(worker.name + ' 님께 테스트 메시지를 보냈습니다.')}", 303)
        error = event.payload.get("error") if event else "발송하지 못했습니다"
        return RedirectResponse(f"{url}?err={quote('발송 실패: ' + str(error))}", 303)

    @app.get("/sites/{site_id}/qr.svg")
    def qr(request: Request, site_id: int):
        import segno

        with lock:
            site = site_or_404(site_id)
        buffer = io.BytesIO()
        segno.make(checkin_url(request, site.checkin_token), error="m").save(
            buffer, kind="svg", scale=6, border=2, dark="#191919", light="#ffffff"
        )
        return Response(buffer.getvalue(), media_type="image/svg+xml")

    # ----------------------------------------------------------- 출역 체크인

    @app.get("/c/{token}", response_class=HTMLResponse)
    def checkin_form(request: Request, token: str):
        with lock:
            site = get_site_by_token(engine.conn, token)
        if site is None:
            raise HTTPException(404, "현장을 찾을 수 없습니다.")
        return page(request, "checkin.html", site=site, done=None)

    @app.post("/c/{token}", response_class=HTMLResponse)
    def checkin(request: Request, token: str, phone: str = Form(...)):
        now = clock()
        with lock:
            site = get_site_by_token(engine.conn, token)
            if site is None:
                raise HTTPException(404, "현장을 찾을 수 없습니다.")
            worker = find_worker_by_phone(engine.conn, site.id, phone)
            if worker is None:
                return page(request, "checkin.html", site=site, done=None,
                            err="등록되지 않은 번호입니다. 반장이나 안전관리자에게 등록을 요청하세요.")
            engine.check_in(site, worker, now)
        return page(request, "checkin.html", site=site, done=worker, now=now)

    # ------------------------------------------------------------- 응급 버튼

    def emergency_site(token: str):
        site = get_site_by_token(engine.conn, token)
        if site is None:
            raise HTTPException(404, "현장을 찾을 수 없습니다.")
        return site

    def emergency_page(request: Request, site, **context) -> HTMLResponse:
        symptoms = context.get("symptoms", [])
        context.setdefault("sms_body", sms_119_body(site.name, site.address, site.lat, site.lon, symptoms))
        return page(
            request, "emergency.html", site=site, red_flags=RED_FLAGS, watch=WATCH, outcomes=OUTCOMES,
            er_demo=er_provider.name == "demo", **context,
        )

    @app.get("/e/{token}", response_class=HTMLResponse)
    def emergency_form(request: Request, token: str):
        with lock:
            site = emergency_site(token)
        return emergency_page(request, site)

    @app.post("/e/{token}", response_class=HTMLResponse)
    async def emergency_submit(request: Request, token: str):
        form = await request.form()
        symptoms = [str(s) for s in form.getlist("symptoms")]
        by = str(form.get("by", ""))
        now = clock()

        def record():
            with lock:
                site = emergency_site(token)
                event, result = engine.record_emergency(site, now, symptoms, by=by)
            return site, event, result

        try:
            site, event, result = await run_in_threadpool(record)
        except ValueError as exc:
            with lock:
                site = emergency_site(token)
            return emergency_page(request, site, err=str(exc), symptoms=symptoms)

        try:
            rooms = await run_in_threadpool(er_provider.nearby, site.lat, site.lon, 5)
            er_error = None
        except Exception as exc:  # 응급실 조회가 실패해도 119 안내와 응급조치는 보여줍니다
            log.warning("응급실 조회 실패: %s", exc)
            rooms, er_error = [], str(exc)
        return emergency_page(
            request, site, event=event, result=result, symptoms=symptoms, rooms=rooms,
            best=recommend(rooms), er_error=er_error,
        )

    @app.post("/e/{token}/{seq}/outcome", response_class=HTMLResponse)
    def emergency_outcome(request: Request, token: str, seq: int, outcome: str = Form(""), by: str = Form("")):
        with lock:
            site = emergency_site(token)
            try:
                engine.record_emergency_outcome(site, clock(), seq, outcome, by=by)
            except ValueError as exc:
                return emergency_page(request, site, err=str(exc))
        return emergency_page(request, site, msg=f"결과를 기록했습니다: {OUTCOMES[outcome]}")

    # --------------------------------------------------------------- 리포트

    @app.get("/sites/{site_id}/reports/{day}")
    def report(site_id: int, day: str, format: str = "html"):
        try:
            target = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "날짜 형식은 YYYY-MM-DD입니다.") from None
        with lock:
            site = site_or_404(site_id)
            data = build_report(engine, site, target, now=clock())
        if format == "pdf":
            try:
                pdf = render_pdf(data)
            except RuntimeError as exc:
                raise HTTPException(500, str(exc)) from None
            filename = f"onswim-{site.id}-{target.isoformat()}.pdf"
            return Response(pdf, media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{filename}"'})
        return HTMLResponse(render_html(data))

    return app


async def _ticker(engine: Engine, lock: threading.Lock, clock: Callable[[], datetime], minutes: int) -> None:
    while True:
        try:
            await run_in_threadpool(_tick_all, engine, lock, clock)
        except Exception:  # 한 번 실패해도 다음 주기에 다시 시도
            log.exception("자동 판정 실패")
        await asyncio.sleep(minutes * 60)


def _tick_all(engine: Engine, lock: threading.Lock, clock: Callable[[], datetime]) -> None:
    with lock:
        sites = list_sites(engine.conn)
    for site in sites:
        with lock:
            try:
                engine.tick(site, clock())
            except WeatherError as exc:
                log.warning("%s 기상 자료 오류: %s", site.name, exc)


def _num(value: str) -> float | None:
    value = value.strip().replace(",", ".")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"숫자가 아닙니다: {value}") from None

