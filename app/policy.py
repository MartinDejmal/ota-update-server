"""Shared attempt timeout and retry rules. Caller owns the SQLite writer transaction."""

from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Attempt, Deployment, Device

Block = Literal["attempt_active", "attempt_result_unknown", "release_blocked", "retry_backoff"]
OPEN = ("started", "image_verified")


def expire_attempts(db: Session, device_id: str | None, settings: Settings, now: datetime) -> int:
    cutoff = now - timedelta(seconds=settings.attempt_idle_timeout_seconds)
    query = select(Attempt).where(Attempt.status.in_(OPEN), Attempt.last_activity_at <= cutoff)
    if device_id is not None:
        query = query.where(Attempt.device_id == device_id)
    expired = list(db.scalars(query.limit(100)))
    for attempt in expired:
        attempt.status = "unknown"
        attempt.closed_at = now
        deployment = db.get(Deployment, attempt.deployment_id)
        if (
            deployment
            and deployment.retry_generation == attempt.retry_generation
            and deployment.result_state != "confirmed"
        ):
            deployment.result_state = "unknown"
    if expired:
        db.flush()
    return len(expired)


def attempt_decision(
    db: Session, device: Device, deployment: Deployment, settings: Settings, now: datetime
) -> Block | None:
    return retry_status(db, device.id, deployment, settings, now)[0]


def retry_status(
    db: Session,
    device_id: str,
    deployment: Deployment,
    settings: Settings,
    now: datetime,
    *,
    project_expiry: bool = False,
) -> tuple[Block | None, datetime | None]:
    opened_query = select(Attempt).where(Attempt.device_id == device_id, Attempt.status.in_(OPEN))
    cutoff = now - timedelta(seconds=settings.attempt_idle_timeout_seconds)
    if project_expiry:
        opened_query = opened_query.where(Attempt.last_activity_at > cutoff)
    opened = db.scalar(opened_query)
    if opened:
        return "attempt_active", None
    generation = (
        Attempt.deployment_id == deployment.id,
        Attempt.retry_generation == deployment.retry_generation,
    )
    latest = db.scalar(
        select(Attempt)
        .where(*generation)
        .order_by(Attempt.started_at.desc(), Attempt.id.desc())
        .limit(1)
    )
    if latest is None:
        return None, None
    if latest.status == "unknown" or (
        project_expiry and latest.status in OPEN and latest.last_activity_at <= cutoff
    ):
        return "attempt_result_unknown", None
    if latest.status in ("confirmed", "rolled_back"):
        return "release_blocked", None
    count = db.execute(select(func.count()).select_from(Attempt).where(*generation)).scalar_one()
    if count >= settings.max_attempts_per_generation:
        return "release_blocked", None
    if latest.status == "failed":
        if latest.error_code not in {"network_timeout", "flash_write_failed", "power_low"}:
            return "release_blocked", None
        # A missing closure timestamp is insufficient evidence to retry safely.
        if latest.closed_at is None:
            return "attempt_result_unknown", None
        next_at = latest.closed_at + timedelta(seconds=settings.retry_backoff_seconds)
        if now < next_at:
            return "retry_backoff", next_at
    return None, None
