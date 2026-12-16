"""Operational counters distinct from transfer evidence and device health."""

from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Attempt, Device, Release
from app.services.catalog import release_availability


def get_overview(db: Session, *, now: datetime, directory: Path) -> dict[str, int]:
    cutoff = now - timedelta(minutes=60)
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
    # No hashing during reads; preserve the last verdict and current availability.
    releases = db.scalars(
        select(Release).where(Release.state == "available").execution_options(yield_per=100)
    )
    unavailable = sum(release_availability(directory, item) != "available" for item in releases)
    return {
        "offline": offline or 0,
        "unknown": counts.get("unknown", 0),
        "failed": counts.get("failed", 0),
        "rolled_back": counts.get("rolled_back", 0),
        "unavailable": unavailable,
    }
