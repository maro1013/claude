"""관리자 웹과 근로자 출역 체크인 페이지 (FastAPI)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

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
)
from ..timeutil import now_kst
from ..weather import WeatherError, make_provider
from .charts import LEVEL_ROLE, forecast_chart, slot_view

log = logging.getLogger("onswim.web")
HERE = Path(__file__).parent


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

    app = FastAPI(title="온쉼", lifespan=lifespan)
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

    def page(request: Request, name: str, **context) -> HTMLResponse:
        context.setdefault("msg", request.query_params.get("msg"))
        context.setdefault("err", request.query_params.get("err"))
        return templates.TemplateResponse(request, name, context)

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

    def checkin_url(request: Request, token: str) -> str:
        base = settings.public_url or str(request.base_url).rstrip("/")
        return f"{base}/c/{token}"

    def emergency_url(request: Request, token: str) -> str:
        base = settings.public_url or str(request.base_url).rstrip("/")
        return f"{base}/e/{token}"

    # ------------------------------------------------------------------ 현장

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        with lock:
            sites = list_sites(engine.conn)
        return page(request, "index.html", sites=sites)

    @app.post("/sites")
    def new_site(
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
                by=by.strip(),
                note=note.strip(),
            )

        return act(site_id, run, "측정값을 기록했습니다.")

    @app.post("/sites/{site_id}/rest/{action}")
    def rest(site_id: int, action: str, by: str = Form("")):
        if action not in ("start", "end"):
            raise HTTPException(404)

        def run():
            site = get_site(engine.conn, site_id)
            (engine.start_rest if action == "start" else engine.end_rest)(site, clock(), by=by.strip())

        return act(site_id, run, "휴식을 시작했습니다." if action == "start" else "휴식을 마쳤습니다.")

    @app.post("/sites/{site_id}/stop/{action}")
    def stop(site_id: int, action: str, by: str = Form(""), reason: str = Form("")):
        if action not in ("start", "end"):
            raise HTTPException(404)

        def run():
            site = get_site(engine.conn, site_id)
            if action == "start":
                engine.start_stop(site, clock(), reason=reason.strip() or "관리자 판단", by=by.strip())
            else:
                engine.end_stop(site, clock(), by=by.strip())

        return act(site_id, run, "작업중지를 기록했습니다." if action == "start" else "작업 재개를 기록했습니다.")

    @app.post("/sites/{site_id}/void")
    def void(site_id: int, seq: int = Form(...), reason: str = Form(""), by: str = Form("")):
        def run():
            engine.void(get_site(engine.conn, site_id), clock(), seq, reason, by=by.strip())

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
            set_worker_active(engine.conn, worker_id, False)
        return RedirectResponse(f"/sites/{site_id}/workers?msg={quote('명단에서 뺐습니다.')}", 303)

    @app.post("/sites/{site_id}/workers/{worker_id}/test")
    def test_message(site_id: int, worker_id: int):
        url = f"/sites/{site_id}/workers"
        with lock:
            site = site_or_404(site_id)
            try:
                worker = get_worker(engine.conn, worker_id)
            except KeyError:
                raise HTTPException(404) from None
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
        worker_name = str(form.get("worker_name", ""))
        by = str(form.get("by", ""))
        now = clock()

        def record():
            with lock:
                site = emergency_site(token)
                event, result = engine.record_emergency(site, now, symptoms, worker_name=worker_name, by=by)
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

