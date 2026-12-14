"""Operational counters distinct from transfer evidence and device health."""

from datetime import timedelta

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.db.models import Attempt, Device, Release
from app.firmware.catalog import release_availability


def add_overview_routes(router: APIRouter) -> None:
    @router.get("/overview")
    def overview(request: Request) -> dict[str, int]:
        cutoff = request.app.state.clock() - timedelta(minutes=60)
        directory = request.app.state.storage.firmware_dir
        with request.app.state.database.session() as db:
            offline = db.scalar(
                select(func.count()).select_from(Device).where(Device.last_seen_at < cutoff)
            )
            counts = {
                status: count
                for status, count in db.execute(
                    select(Attempt.status, func.count())
                    .where(Attempt.status.in_(("unknown", "failed", "rolled_back")))
                    .group_by(Attempt.status)
                )
            }
            # No hashing on dashboard requests. Check current file availability
            # and the last integrity verdict, excluding intentionally withdrawn builds.
            releases = db.scalars(
                select(Release).where(Release.state == "available").execution_options(yield_per=100)
            )
            unavailable = sum(
                release_availability(directory, item) != "available" for item in releases
            )
        return {
            "offline": offline or 0,
            "unknown": counts.get("unknown", 0),
            "failed": counts.get("failed", 0),
            "rolled_back": counts.get("rolled_back", 0),
            "unavailable": unavailable,
        }
