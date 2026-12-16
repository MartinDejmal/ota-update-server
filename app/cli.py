"""Command line entry points for explicit setup and operation."""

import argparse
import json
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from app.config import Settings
from app.db import Database
from app.storage import Storage


def main() -> None:
    parser = argparse.ArgumentParser(prog="ota-server")
    commands = parser.add_subparsers(dest="command", required=True)
    database = commands.add_parser("db")
    database.add_subparsers(dest="action", required=True).add_parser("upgrade")
    commands.add_parser("expire-attempts")
    commands.add_parser("mcp-preflight")
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, choices=[1], default=1)
    health = commands.add_parser("healthcheck")
    health.add_argument("--url", required=True)
    admin = commands.add_parser("admin")
    actions = admin.add_subparsers(dest="action", required=True)
    for action in ("create", "reset-password", "revoke-sessions"):
        actions.add_parser(action)
    maintenance = commands.add_parser("maintenance").add_subparsers(dest="action", required=True)
    maintenance.add_parser("run").add_argument("--audit", action="store_true")
    maintenance.add_parser("audit")
    backup = commands.add_parser("offline-backup")
    backup.add_argument("destination", type=Path)
    backup.add_argument("--server-version", required=True)
    backup.add_argument("--offline", action="store_true", required=True)
    restore = commands.add_parser("offline-restore")
    restore.add_argument("backup", type=Path)
    restore.add_argument("--offline", action="store_true", required=True)
    commands.add_parser("recovery-verify")
    args = parser.parse_args()
    if args.command == "healthcheck":
        try:
            with urlopen(args.url, timeout=3) as response:
                if response.status != 200:
                    raise SystemExit(1)
        except (URLError, OSError):
            raise SystemExit(1) from None
        return
    if args.command == "mcp-preflight":
        from app.mcp_server.preflight import run

        run()
        return
    settings = Settings()
    if args.command == "maintenance":
        from app.maintenance import MaintenanceBusy, run_audit, run_maintenance

        try:
            report = (
                run_audit(settings)
                if args.action == "audit"
                else run_maintenance(settings, audit=args.audit)
            )
        except MaintenanceBusy:
            raise SystemExit("Maintenance is already running.") from None
        print(json.dumps(report, sort_keys=True))
        if report.get("integrity", {}).get("failures"):
            raise SystemExit(2)
        return
    if args.command in {"offline-backup", "offline-restore", "recovery-verify"}:
        from app.recovery import RecoveryError, create_backup, restore_backup, verify_recovery

        try:
            if args.command == "offline-backup":
                report = create_backup(
                    settings.data_dir,
                    args.destination,
                    server_version=args.server_version,
                    offline=args.offline,
                )
            elif args.command == "offline-restore":
                report = restore_backup(args.backup, settings.data_dir, offline=args.offline)
            else:
                report = verify_recovery(settings.data_dir)
        except (RecoveryError, OSError) as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(report, sort_keys=True))
        return
    if args.command == "db":
        db = Database(settings)
        try:
            db.upgrade()
            Storage(settings.data_dir).initialize()
        finally:
            db.dispose()
        return
    if args.command == "expire-attempts":
        from datetime import UTC, datetime

        from sqlalchemy import text

        from app.policy import expire_attempts

        db = Database(settings)
        try:
            db.verify_schema()
            now = datetime.now(UTC)
            total = 0
            while True:
                with db.session() as session, session.begin():
                    session.execute(text("BEGIN IMMEDIATE"))
                    count = expire_attempts(session, None, settings, now)
                total += count
                if not count:
                    break
            print(f"Expired attempts: {total}")
        finally:
            db.dispose()
        return
    if args.command == "admin":
        from app.security.admin_commands import run_admin_command

        run_admin_command(settings, args.action)
        return
    import uvicorn

    from app.main import create_app
    from app.safe_logging import logging_config

    uvicorn.run(
        create_app(settings),
        host=args.host,
        port=args.port,
        workers=1,
        access_log=False,
        log_config=logging_config(),
        proxy_headers=bool(settings.trusted_proxy_ips),
        forwarded_allow_ips=settings.trusted_proxy_ips,
    )


if __name__ == "__main__":
    main()
