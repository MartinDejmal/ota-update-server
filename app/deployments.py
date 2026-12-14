"""Explicit per-device release assignments and shared eligibility rules."""

from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import UUID4, BaseModel
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session

from app.db.models import AdminCredential, Deployment, Device, Release
from app.errors import APIError
from app.firmware.catalog import release_availability
from app.pagination import decode_cursor, encode_cursor
from app.policy import Block, expire_attempts, retry_status
from app.schemas import DeploymentCreate, Reason
from app.security.audit import record_admin_change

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


def add_deployment_admin_routes(router: APIRouter) -> None:
    @router.get("/devices/{device_id}/eligibility")
    def eligibility(request: Request, device_id: UUID4, release_id: UUID4) -> dict[str, str | None]:
        with request.app.state.database.session() as db:
            _, _, reason = assignment_check(
                db, device_id, release_id, request.app.state.storage.firmware_dir
            )
            return {"reason": reason}

    @router.post("/deployments", status_code=201, response_model=DeploymentResponse)
    def create_deployment(request: Request, body: DeploymentCreate):
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            device, release, decision = assignment_check(
                db, body.device_id, body.release_id, request.app.state.storage.firmware_dir
            )
            if decision is not None:
                raise APIError(409, decision)
            credential = db.get(AdminCredential, 1)
            if credential is None:
                raise APIError(401, "authentication_required")
            now = request.app.state.clock()
            deployment = Deployment(
                device_id=device.id,
                release_id=release.id,
                created_at=now,
                generation_started_at=now,
            )
            db.add(deployment)
            db.flush()
            audit = record_admin_change(
                db,
                actor=credential.username,
                action="deployment.create",
                object_type="deployment",
                object_id=deployment.id,
                change={"device_id": device.id, "release_id": release.id},
            )
            audit.received_at = now
            result = deployment_response(deployment)
        return result

    @router.get("/deployments", response_model=DeploymentList)
    def list_deployments(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        device_id: UUID4 | None = None,
        release_id: UUID4 | None = None,
        state: Literal["active", "cancelled", "completed"] | None = None,
    ):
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
        with request.app.state.database.session() as db:
            deployments = list(
                db.scalars(
                    query.order_by(Deployment.created_at.desc(), Deployment.id.desc()).limit(
                        limit + 1
                    )
                )
            )
            more = len(deployments) > limit
            deployments = deployments[:limit]
            return {
                "items": [deployment_response(d) for d in deployments],
                "next_cursor": encode_cursor(deployments[-1].created_at, deployments[-1].id)
                if more
                else None,
            }

    @router.get("/deployments/{deployment_id}", response_model=DeploymentDetail)
    def deployment_detail(request: Request, deployment_id: UUID4):
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            deployment = db.get(Deployment, str(deployment_id))
            if deployment is None:
                raise APIError(404, "not_found")
            settings = request.app.state.settings
            now = request.app.state.clock()
            expire_attempts(db, deployment.device_id, settings, now)
            block, next_at = (
                retry_status(db, deployment.device_id, deployment, settings, now)
                if deployment.control_state == "active"
                else (None, None)
            )
            return DeploymentDetail(
                **deployment_response(deployment).model_dump(),
                retry_block=block,
                next_retry_at=next_at,
            )

    @router.post("/deployments/{deployment_id}/retry", response_model=DeploymentResponse)
    def retry_deployment(request: Request, deployment_id: UUID4, body: Reason):
        if not body.reason.strip():
            raise APIError(422, "reason_required")
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            deployment = db.get(Deployment, str(deployment_id))
            if deployment is None:
                raise APIError(404, "not_found")
            if deployment.control_state != "active":
                raise APIError(409, "deployment_inactive")
            settings = request.app.state.settings
            now = request.app.state.clock()
            expire_attempts(db, deployment.device_id, settings, now)
            block, _ = retry_status(db, deployment.device_id, deployment, settings, now)
            if block == "attempt_active":
                raise APIError(409, "attempt_active")
            if block is None or deployment.result_state == "confirmed":
                raise APIError(409, "retry_not_required")
            credential = db.get(AdminCredential, 1)
            if credential is None:
                raise APIError(401, "authentication_required")
            deployment.retry_generation += 1
            deployment.generation_started_at = now
            audit = record_admin_change(
                db,
                actor=credential.username,
                action="deployment.retry",
                object_type="deployment",
                object_id=deployment.id,
                reason=body.reason.strip(),
                change={"retry_generation": deployment.retry_generation, "previous_block": block},
            )
            audit.received_at = now
            return deployment_response(deployment)

    @router.post("/deployments/{deployment_id}/cancel", response_model=DeploymentResponse)
    def cancel_deployment(request: Request, deployment_id: UUID4, body: Reason):
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            deployment = db.get(Deployment, str(deployment_id))
            if deployment is None:
                raise APIError(404, "not_found")
            if deployment.control_state == "completed":
                raise APIError(409, "deployment_completed")
            if deployment.control_state != "cancelled":
                deployment.control_state = "cancelled"
                deployment.cancelled_at = request.app.state.clock()
                deployment.reason = body.reason
                credential = db.get(AdminCredential, 1)
                if credential is None:
                    raise APIError(401, "authentication_required")
                audit = record_admin_change(
                    db,
                    actor=credential.username,
                    action="deployment.cancel",
                    object_type="deployment",
                    object_id=deployment.id,
                    reason=body.reason,
                    change={"control_state": "cancelled"},
                )
                audit.received_at = request.app.state.clock()
            result = deployment_response(deployment)
        return result
