"""Explicit per-device release assignments and shared eligibility rules."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import UUID4, BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Attempt, Deployment, Device, Release
from app.errors import APIError
from app.pagination import decode_cursor, encode_cursor
from app.policy import OPEN, Block, expire_attempts, retry_status
from app.security.audit import record_admin_change
from app.services import Actor
from app.services.catalog import release_availability

COMPATIBILITY = ("product", "hardware_revision", "chip", "ota_layout", "signing_profile")
EligibilityBlock = Literal["release_unavailable", "incompatible", "already_running"]


def release_eligibility(
    device: Device, release: Release, directory: Path, *, require_slot: bool = False
) -> EligibilityBlock | None:
    if release_availability(directory, release) != "available":
        return "release_unavailable"
    if any(getattr(device, field) != getattr(release, field) for field in COMPATIBILITY):
        return "incompatible"
    if device.observed_artifact_sha256 == release.artifact_sha256:
        return "already_running"
    if device.observed_build is not None and release.build <= device.observed_build:
        return "incompatible"
    capacity = device.ota_slot_size
    if (capacity is None and require_slot) or (capacity is not None and capacity < release.size):
        return "incompatible"
    return None


class DeploymentResponse(BaseModel):
    id: UUID4
    device_id: UUID4
    release_id: UUID4
    control_state: Literal["active", "cancelled", "completed"]
    result_state: str
    retry_generation: int
    generation_started_at: datetime
    created_at: datetime
    cancelled_at: datetime | None
    confirmed_at: datetime | None
    reason: str | None


class DeploymentDetail(DeploymentResponse):
    retry_block: Block | None
    next_retry_at: datetime | None


class DeploymentList(BaseModel):
    items: list[DeploymentResponse]
    next_cursor: str | None


def deployment_response(deployment: Deployment) -> DeploymentResponse:
    return DeploymentResponse.model_validate(deployment, from_attributes=True)


def assignment_check(
    db: Session, device_id: UUID4, release_id: UUID4, directory: Path
) -> tuple[Device, Release, str | None]:
    device = db.get(Device, str(device_id))
    release = db.get(Release, str(release_id))
    if device is None or release is None:
        raise APIError(404, "not_found")
    active = db.scalar(
        select(Deployment.id).where(
            Deployment.device_id == device.id, Deployment.control_state == "active"
        )
    )
    decision = (
        "active_deployment_exists" if active else release_eligibility(device, release, directory)
    )
    return device, release, decision


class DeploymentObservation(DeploymentDetail):
    observed_at: datetime
    timeout_due: bool


def get_deployment(db: Session, deployment_id: UUID4 | str) -> Deployment:
    deployment = db.get(Deployment, str(deployment_id))
    if deployment is None:
        raise APIError(404, "not_found")
    return deployment


def deployment_detail(
    db: Session, deployment_id: UUID4 | str, settings: Settings, now: datetime
) -> DeploymentObservation:
    """Observe retry policy without expiring or changing any attempt."""
    deployment = get_deployment(db, deployment_id)
    block, next_at = (
        retry_status(db, deployment.device_id, deployment, settings, now)
        if deployment.control_state == "active"
        else (None, None)
    )
    timeout_due = (
        db.scalar(
            select(Attempt.id)
            .where(
                Attempt.deployment_id == deployment.id,
                Attempt.status.in_(OPEN),
                Attempt.last_activity_at
                <= now - timedelta(seconds=settings.attempt_idle_timeout_seconds),
            )
            .limit(1)
        )
        is not None
    )
    return DeploymentObservation(
        **deployment_response(deployment).model_dump(),
        retry_block=block,
        next_retry_at=next_at,
        observed_at=now,
        timeout_due=timeout_due,
    )


def list_deployments(
    db: Session,
    *,
    limit: int = 50,
    cursor: str | None = None,
    device_id: UUID4 | str | None = None,
    release_id: UUID4 | str | None = None,
    state: Literal["active", "cancelled", "completed"] | None = None,
) -> DeploymentList:
    query = select(Deployment)
    for field, value in (
        (Deployment.device_id, str(device_id) if device_id else None),
        (Deployment.release_id, str(release_id) if release_id else None),
        (Deployment.control_state, state),
    ):
        if value is not None:
            query = query.where(field == value)
    if cursor:
        created_at, identifier = decode_cursor(cursor)
        query = query.where(
            or_(
                Deployment.created_at < created_at,
                and_(Deployment.created_at == created_at, Deployment.id < identifier),
            )
        )
    deployments = list(
        db.scalars(
            query.order_by(Deployment.created_at.desc(), Deployment.id.desc()).limit(limit + 1)
        )
    )
    more = len(deployments) > limit
    deployments = deployments[:limit]
    return DeploymentList(
        items=[deployment_response(d) for d in deployments],
        next_cursor=encode_cursor(deployments[-1].created_at, deployments[-1].id) if more else None,
    )


def create_deployment(
    db: Session,
    actor: Actor,
    device_id: UUID4,
    release_id: UUID4,
    directory: Path,
    now: datetime,
    audit_context: dict | None = None,
) -> DeploymentResponse:
    device, release, decision = assignment_check(db, device_id, release_id, directory)
    if decision is not None:
        raise APIError(409, decision)
    deployment = Deployment(
        device_id=device.id, release_id=release.id, created_at=now, generation_started_at=now
    )
    db.add(deployment)
    db.flush()
    audit = record_admin_change(
        db,
        actor=actor.name,
        action="deployment.create",
        object_type="deployment",
        object_id=deployment.id,
        change={"device_id": device.id, "release_id": release.id, **(audit_context or {})},
    )
    audit.received_at = now
    return deployment_response(deployment)


def retry_deployment(
    db: Session,
    actor: Actor,
    deployment_id: UUID4 | str,
    reason: str,
    settings: Settings,
    now: datetime,
    audit_context: dict | None = None,
) -> DeploymentResponse:
    if not reason.strip():
        raise APIError(422, "reason_required")
    deployment = get_deployment(db, deployment_id)
    if deployment.control_state != "active":
        raise APIError(409, "deployment_inactive")
    expire_attempts(db, deployment.device_id, settings, now)
    block, _ = retry_status(db, deployment.device_id, deployment, settings, now)
    if block == "attempt_active":
        raise APIError(409, "attempt_active")
    if block is None or deployment.result_state == "confirmed":
        raise APIError(409, "retry_not_required")
    deployment.retry_generation += 1
    deployment.generation_started_at = now
    audit = record_admin_change(
        db,
        actor=actor.name,
        action="deployment.retry",
        object_type="deployment",
        object_id=deployment.id,
        reason=reason.strip(),
        change={
            "retry_generation": deployment.retry_generation,
            "previous_block": block,
            **(audit_context or {}),
        },
    )
    audit.received_at = now
    return deployment_response(deployment)


def cancel_deployment(
    db: Session,
    actor: Actor,
    deployment_id: UUID4 | str,
    reason: str,
    now: datetime,
    audit_context: dict | None = None,
) -> DeploymentResponse:
    deployment = get_deployment(db, deployment_id)
    if deployment.control_state == "completed":
        raise APIError(409, "deployment_completed")
    if deployment.control_state != "cancelled":
        deployment.control_state = "cancelled"
        deployment.cancelled_at = now
        deployment.reason = reason
        audit = record_admin_change(
            db,
            actor=actor.name,
            action="deployment.cancel",
            object_type="deployment",
            object_id=deployment.id,
            reason=reason,
            change={"control_state": "cancelled", **(audit_context or {})},
        )
        audit.received_at = now
    return deployment_response(deployment)
