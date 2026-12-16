"""Deployment proposal payloads and approval preconditions."""

from datetime import datetime, timedelta
from typing import Any

from pydantic import UUID4, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Attempt, Deployment, Device, Release
from app.errors import APIError
from app.policy import OPEN, retry_status
from app.schemas import DeploymentCreate, Input
from app.services import deployment_check, deployments
from app.services.release_changes import fingerprint


class CancelPayload(Input):
    deployment_id: UUID4


class RetryPayload(CancelPayload):
    expected_generation: int = Field(ge=0, le=2**63 - 1, strict=True)


PAYLOADS: dict[str, type[Input]] = {
    "deployment.create": DeploymentCreate,
    "deployment.cancel": CancelPayload,
    "deployment.retry": RetryPayload,
}


def rows(db: Session, action: str, payload: dict) -> tuple[Device, Release, Deployment | None]:
    deployment = None
    if action != "deployment.create":
        deployment = deployments.get_deployment(db, payload["deployment_id"])
    device = db.get(
        Device, deployment.device_id if deployment else payload["device_id"], populate_existing=True
    )
    release = db.get(
        Release,
        deployment.release_id if deployment else payload["release_id"],
        populate_existing=True,
    )
    if device is None or release is None:
        raise APIError(404, "not_found")
    return device, release, deployment


def snapshot(
    db: Session, action: str, payload: dict, settings: Settings, now: datetime
) -> tuple[dict, str]:
    device, release, deployment = rows(db, action, payload)
    conditions: dict[str, Any] = {}
    if deployment is None:
        impact = deployment_check.check(db, device.id, release.id, settings.firmware_dir)
        if not impact["allowed"]:
            raise APIError(409, impact["reason"])
        impact["device_count"] = 1
    else:
        impact = {
            "deployment_id": deployment.id,
            "device_id": device.id,
            "release_id": release.id,
            "control_state": deployment.control_state,
            "result_state": deployment.result_state,
            "retry_generation": deployment.retry_generation,
            "current_build": device.observed_build,
            "current_sha256": device.observed_artifact_sha256,
            "target_build": release.build,
            "target_sha256": release.artifact_sha256,
            **{field: getattr(release, field) for field in deployments.COMPATIBILITY},
        }
        if deployment.control_state == "completed":
            raise APIError(409, "deployment_completed")
        if deployment.control_state != "active":
            raise APIError(409, "deployment_inactive")
        if action == "deployment.cancel":
            impact["warning"] = (
                "Cancellation stops future offers; an already downloaded image may still run."
            )
        else:
            if deployment.retry_generation != payload["expected_generation"]:
                raise APIError(409, "stale_change")
            # A new generation must not revive an unavailable or incompatible release.
            blocked = deployments.release_eligibility(
                device, release, settings.firmware_dir, require_slot=True
            )
            if blocked is not None:
                raise APIError(409, blocked)
            if device.token_digest is None:
                raise APIError(409, "credentials_inactive")
            attempts = list(
                db.scalars(
                    select(Attempt)
                    .where(
                        Attempt.device_id == device.id,
                        or_(
                            and_(
                                Attempt.deployment_id == deployment.id,
                                Attempt.retry_generation == deployment.retry_generation,
                            ),
                            Attempt.status.in_(OPEN),
                        ),
                    )
                    .order_by(Attempt.started_at.desc(), Attempt.id.desc())
                )
            )
            cutoff = now - timedelta(seconds=settings.attempt_idle_timeout_seconds)
            block, next_at = retry_status(
                db, device.id, deployment, settings, now, project_expiry=True
            )
            if block == "attempt_active":
                raise APIError(409, "attempt_active")
            if block is None or deployment.result_state == "confirmed":
                raise APIError(409, "retry_not_required")
            impact.update(
                expected_generation=payload["expected_generation"],
                retry_block=block,
                next_retry_at=next_at.isoformat() if next_at else None,
            )
            conditions["attempts"] = [
                [
                    row.id,
                    row.retry_generation,
                    "unknown"
                    if row.status in OPEN and row.last_activity_at <= cutoff
                    else row.status,
                    row.error_code,
                ]
                for row in attempts
                if (
                    row.deployment_id == deployment.id
                    and row.retry_generation == deployment.retry_generation
                )
                or (row.status in OPEN and row.last_activity_at > cutoff)
            ]
            if any(
                row.status in OPEN
                and row.last_activity_at <= cutoff
                and row.deployment_id == deployment.id
                and row.retry_generation == deployment.retry_generation
                for row in attempts
            ):
                impact["result_state"] = "unknown"
    conditions["impact"] = impact
    conditions["device_compatibility"] = [
        getattr(device, field) for field in deployments.COMPATIBILITY
    ]
    return impact, fingerprint(conditions)
