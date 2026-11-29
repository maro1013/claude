"""명령줄 진입점: python -m onswim <명령>."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, time
from pathlib import Path

from .config import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="onswim", description="온쉼 옥외작업 기상안전 매니저")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="관리자 웹 서버 실행")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    sim = sub.add_parser("simulate", help="폭염경보 날 시나리오를 데모 기상으로 하루 돌려 보기")
    sim.add_argument("--date", type=date.fromisoformat, default=date(2027, 7, 20))
    sim.add_argument("--db", default=":memory:", help="기록을 남길 SQLite 파일 (기본: 메모리)")
    sim.add_argument("--report", type=Path, help="리포트 저장 경로 (.pdf 또는 .html)")

    sub.add_parser("seed-demo", help="데모 현장과 근로자 42명을 DB에 만들고 오늘 출역 처리")

    sub.add_parser("tick", help="모든 현장을 한 번 판정 (cron 등 외부 스케줄러용)")

    sub.add_parser("templates", help="카카오 알림톡에 등록할 템플릿 문안 출력")

    pg = sub.add_parser("purge-workers", help="명단에서 뺀 근로자의 개인정보 파기 (원장은 그대로)")
    pg.add_argument("--site", type=int, help="이 현장만 (기본: 전체)")

    cu = sub.add_parser("create-user", help="관리자 웹 계정 만들기 (첫 관리자 포함)")
    cu.add_argument("--login", required=True)
    cu.add_argument("--name", required=True)
    cu.add_argument("--role", choices=["admin", "manager"], default="manager")
    cu.add_argument("--password-stdin", action="store_true", help="비밀번호를 표준 입력 첫 줄에서 읽기")

    rep = sub.add_parser("report", help="하루 증빙 리포트 저장")
    rep.add_argument("--site", type=int, required=True)
    rep.add_argument("--date", type=date.fromisoformat, required=True)
    rep.add_argument("--out", type=Path, required=True, help=".pdf 또는 .html")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()

    if args.command == "serve":
        import uvicorn

        from .web.app import create_app

        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return 0

    if args.command == "templates":
        from .notify import TEMPLATES, variables_of

        for kind, text in TEMPLATES["ko"].items():
            print(f"## {kind}  (변수: {', '.join(variables_of(kind))})")
            print(text)
            print()
        return 0

    if args.command == "simulate":
        from .report import build_report
        from .simulate import run, summarize

        result = run(args.date, db_path=args.db)
        for line in summarize(result.events):
            print(line)
        if args.report:
            from .timeutil import at_kst

            report = build_report(result.engine, result.site, result.day, now=at_kst(result.day, time(18, 30)))
            _save_report(report, args.report)
            print(f"리포트 저장: {args.report}")
        return 0

    engine = _engine(settings)

    if args.command == "purge-workers":
        from .store import purge_inactive_workers

        count = purge_inactive_workers(engine.conn, args.site)
        print(f"근로자 {count}명의 개인정보를 파기했습니다.")
        return 0

    if args.command == "create-user":
        from . import auth

        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\n")
        else:
            import getpass

            password = getpass.getpass("비밀번호(10자 이상): ")
            if getpass.getpass("한 번 더: ") != password:
                print("두 비밀번호가 다릅니다.", file=sys.stderr)
                return 1
        try:
            user = auth.create_user(
                engine.conn, args.login, args.name, password, role=args.role, must_change_password=False
            )
        except auth.AuthError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"{user.role_label} 계정을 만들었습니다: {user.login} ({user.name})")
        return 0

    if args.command == "seed-demo":
        from .simulate import seed_demo_site
        from .store import list_workers
        from .timeutil import now_kst

        now = now_kst()
        site = seed_demo_site(engine.conn, now.date())
        for worker in list_workers(engine.conn, site.id):
            if worker.role == "worker":
                engine.check_in(site, worker, now)
        print(f"데모 현장 {site.id}번을 만들었습니다: {site.name} (DB {settings.db_path})")
        from . import auth

        if auth.count_users(engine.conn) == 0:
            password = auth.temporary_password()
            auth.create_user(engine.conn, "admin", "데모 관리자", password, role="admin", must_change_password=True)
            print(f"관리자 계정: admin / {password}  (첫 로그인 때 비밀번호를 바꿉니다)")
        return 0

    if args.command == "tick":
        from .store import list_sites
        from .timeutil import now_kst

        for site in list_sites(engine.conn):
            written = engine.tick(site, now_kst())
            print(f"{site.name}: 새 기록 {len(written)}건")
        return 0

    if args.command == "report":
        from .report import build_report
        from .store import get_site

        report = build_report(engine, get_site(engine.conn, args.site), args.date)
        _save_report(report, args.out)
        print(f"리포트 저장: {args.out}")
        return 0

    return 1


def _engine(settings: Settings):
    from .engine import Engine
    from .notify import make_notifier
    from .rules import load_ruleset
    from .store import connect
    from .weather import make_provider

    return Engine(
        connect(settings.db_path),
        make_provider(settings.weather, settings.kma_service_key),
        load_ruleset(settings.ruleset),
        make_notifier(settings),
    )


def _save_report(report, path: Path) -> None:
    from .report import render_html, render_pdf

    if path.suffix.lower() == ".pdf":
        path.write_bytes(render_pdf(report))
    else:
        path.write_text(render_html(report), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
