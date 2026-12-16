"""Client-owned OTA attempt identities and serialized start authorization."""

import hashlib
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import UUID4, BaseModel
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Attempt, Deployment, Device, Offer, Release
from app.errors import APIError
from app.policy import attempt_decision, expire_attempts
from app.schemas import ErrorResponse, StartAttempt
from app.security.device import authenticate_device, device_bearer
from app.services.deployments import release_eligibility


class AttemptResponse(BaseModel):
    attempt_id: UUID4
    status: Literal["started", "image_verified", "confirmed", "failed", "rolled_back", "unknown"]


def _start_or_replay(
    db: Session, device: Device, body: StartAttempt, request: Request, digest: str, now: datetime
) -> tuple[dict[str, str], int]:
    settings = request.app.state.settings
    normalized = body.model_dump(mode="json")
    existing = db.get(Attempt, str(body.attempt_id))
    if existing is not None:
        if existing.device_id != device.id:
            raise APIError(404, "not_found")
        if existing.body_digest != digest:
            raise APIError(409, "idempotency_conflict")
        return {"attempt_id": existing.id, "status": existing.status}, 200
    offer = db.get(Offer, str(body.offer_id))
    deployment = db.get(Deployment, offer.deployment_id) if offer else None
    if deployment is None or deployment.device_id != device.id:
        raise APIError(404, "not_found")
    assert offer is not None
    source = normalized["from_firmware"]
    if (
        offer.created_at > now
        or offer.expires_at <= now
        or deployment.control_state != "active"
        or offer.retry_generation != deployment.retry_generation
        or source != offer.from_firmware
        or source["build"] != device.observed_build
        or source["sha256"] != device.observed_artifact_sha256
    ):
        raise APIError(409, "offer_not_startable")
    if device.min_ota_battery_mv is not None and (
        device.battery_mv is None or device.battery_mv < device.min_ota_battery_mv
    ):
        raise APIError(409, "offer_not_startable")
    release = db.get(Release, deployment.release_id)
    if (
        release is None
        or release_eligibility(
            device, release, request.app.state.storage.firmware_dir, require_slot=True
        )
        is not None
        or attempt_decision(db, device, deployment, settings, now) is not None
    ):
        raise APIError(409, "offer_not_startable")
    attempt = Attempt(
        id=str(body.attempt_id),
        offer_id=offer.id,
        device_id=device.id,
        deployment_id=deployment.id,
        body_digest=digest,
        from_firmware=source,
        to_firmware={
            "build": release.build,
            "sha256": release.artifact_sha256,
            "version": release.version,
        },
        retry_generation=deployment.retry_generation,
        status="started",
        started_at=now,
        last_activity_at=now,
        max_sequence=0,
    )
    try:
        # A uniqueness collision rolls back the start, preserving timeout updates.
        with db.begin_nested():
            db.add(attempt)
            deployment.result_state = "started"
            db.flush()
    except IntegrityError as exc:
        raise APIError(409, "offer_not_startable") from exc
    return {"attempt_id": attempt.id, "status": attempt.status}, 201


def add_attempt_routes(router: APIRouter) -> None:
    @router.post(
        "/attempts",
        status_code=201,
        response_model=AttemptResponse,
        responses={
            200: {"model": AttemptResponse, "description": "Existing attempt's current state"},
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    def start_attempt(
        body: StartAttempt,
        request: Request,
        response: Response,
        auth: Annotated[HTTPAuthorizationCredentials | None, Security(device_bearer)],
    ):
        normalized = body.model_dump(mode="json")
        digest = hashlib.sha256(
            json.dumps(
                normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
        authorization = f"{auth.scheme} {auth.credentials}" if auth else None
        settings = request.app.state.settings
        with request.app.state.database.session() as db, db.begin():
            # Serialize authentication, policy checks and insertion across SQLite writers.
            db.execute(text("BEGIN IMMEDIATE"))
            now = request.app.state.clock()
            device = authenticate_device(authorization, db)
            request.state.device_id = device.id
            request.state.attempt_id = str(body.attempt_id)
            expire_attempts(db, device.id, settings, now)
            # Timeouts are independent evidence and persist even when this start is denied.
            error = None
            try:
                result, status_code = _start_or_replay(db, device, body, request, digest, now)
            except APIError as exc:
                error = exc
        if error is not None:
            raise error
        response.status_code = status_code
        return result
