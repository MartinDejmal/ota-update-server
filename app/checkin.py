"""Transactional device contacts and durable, bounded idempotence."""

import hashlib
import json
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import Settings, firmware_url
from app.db.models import (
    Attempt,
    CheckIn,
    Deployment,
    Device,
    FirmwareObservation,
    Offer,
    Release,
    RequestDedup,
)
from app.deployments import release_eligibility
from app.errors import APIError
from app.schemas import CheckInIn, CheckInResponse, ErrorResponse
from app.security.device import authenticate_device

device_bearer = HTTPBearer(scheme_name="DeviceBearer", auto_error=False)


def attempt_decision(
    db: Session, device: Device, deployment: Deployment, settings: Settings, now: datetime
) -> Literal["attempt_active", "attempt_result_unknown", "release_blocked", "retry_backoff"] | None:
    opened = db.scalar(
        select(Attempt).where(
            Attempt.device_id == device.id,
            Attempt.status.in_(["started", "image_verified"]),
        )
    )
    if opened:
        return "attempt_active"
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
        return None
    if latest.status == "unknown":
        return "attempt_result_unknown"
    if latest.status in ("confirmed", "rolled_back"):
        return "release_blocked"
    count = db.execute(select(func.count()).select_from(Attempt).where(*generation)).scalar_one()
    if count >= settings.max_attempts_per_generation:
        return "release_blocked"
    if latest.status == "failed":
        if latest.error_code not in {"network_timeout", "flash_write_failed", "power_low"}:
            return "release_blocked"
        # A missing closure timestamp is insufficient evidence to retry safely.
        if latest.closed_at is None:
            return "attempt_result_unknown"
        if now < latest.closed_at + timedelta(seconds=settings.retry_backoff_seconds):
            return "retry_backoff"
    return None


def add_checkin_routes(router: APIRouter) -> None:
    @router.post(
        "/check-in",
        response_model=CheckInResponse,
        responses={
            400: {"model": ErrorResponse, "description": "Malformed JSON"},
            401: {"model": ErrorResponse, "description": "Device credential required"},
            409: {"model": ErrorResponse, "description": "Request conflict or events unavailable"},
            413: {"model": ErrorResponse, "description": "Request too large"},
            415: {"model": ErrorResponse, "description": "Expected JSON"},
            422: {"model": ErrorResponse, "description": "Invalid check-in"},
            503: {"model": ErrorResponse, "description": "Storage temporarily unavailable"},
        },
    )
    def check_in(
        body: CheckInIn,
        request: Request,
        auth: Annotated[HTTPAuthorizationCredentials | None, Security(device_bearer)],
    ):
        normalized = body.model_dump(mode="json")
        serialized = json.dumps(
            normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        settings = request.app.state.settings
        authorization = f"{auth.scheme} {auth.credentials}" if auth else None
        request_id = str(body.request_id)
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            now = request.app.state.clock()
            device = authenticate_device(authorization, db)
            dedup = db.get(RequestDedup, (device.id, request_id))
            if dedup and dedup.expires_at > now:
                if dedup.body_digest != digest:
                    raise APIError(409, "idempotency_conflict")
                return dedup.response
            # The common OTA event ingestion service will be connected in stage 4.
            if body.events:
                raise APIError(409, "events_not_supported")
            if dedup:
                db.delete(dedup)
                db.flush()
            firmware = body.firmware.model_dump(mode="json")
            previous = (
                {"build": device.observed_build, "sha256": device.observed_artifact_sha256}
                if device.observed_build is not None
                else None
            )
            changed = previous is None or (
                device.observed_build != body.firmware.build
                or device.observed_artifact_sha256 != body.firmware.sha256
            )
            device.last_seen_at = now
            device.observed_build = body.firmware.build
            device.observed_artifact_sha256 = body.firmware.sha256
            device.ota_slot_size = body.ota_slot_size
            device.battery_mv = body.battery_mv
            device.rssi = body.rssi
            contact = CheckIn(
                id=str(uuid4()),
                device_id=device.id,
                request_id=request_id,
                received_at=now,
                firmware=firmware,
                battery_mv=body.battery_mv,
                rssi=body.rssi,
                reset_reason=body.reset_reason,
                ota_slot_size=body.ota_slot_size,
                decision="no_assignment",
            )
            db.add(contact)
            db.flush()
            if changed:
                db.add(
                    FirmwareObservation(
                        device_id=device.id,
                        check_in_id=contact.id,
                        received_at=now,
                        previous_firmware=previous,
                        firmware=firmware,
                    )
                )
            deployment = db.scalar(
                select(Deployment).where(
                    Deployment.device_id == device.id,
                    Deployment.control_state == "active",
                )
            )
            decision: str | None = "no_assignment"
            manifest = None
            if deployment:
                contact.deployment_id = deployment.id
                release = db.get(Release, deployment.release_id)
                decision = (
                    release_eligibility(
                        device, release, request.app.state.storage.firmware_dir, require_slot=True
                    )
                    if release
                    else "release_unavailable"
                )
                if decision is None:
                    decision = attempt_decision(db, device, deployment, settings, now)
                if decision is None and device.min_ota_battery_mv is not None:
                    if body.battery_mv is None:
                        decision = "battery_unknown"
                    elif body.battery_mv < device.min_ota_battery_mv:
                        decision = "battery_low"
                if decision is None:
                    offer = Offer(
                        id=str(uuid4()),
                        deployment_id=deployment.id,
                        check_in_id=contact.id,
                        created_at=now,
                        expires_at=now + timedelta(seconds=settings.offer_ttl_seconds),
                        retry_generation=deployment.retry_generation,
                        from_firmware=firmware,
                        manifest={},
                    )
                    manifest = {
                        "offer_id": offer.id,
                        "deployment_id": deployment.id,
                        "release_id": release.id,
                        **{
                            key: getattr(release, key)
                            for key in (
                                "product",
                                "hardware_revision",
                                "chip",
                                "ota_layout",
                                "signing_profile",
                                "build",
                                "version",
                                "size",
                            )
                        },
                        "sha256": release.artifact_sha256,
                        "url": firmware_url(settings, release.id),
                        "offer_expires_at": offer.expires_at.isoformat(),
                    }
                    offer.manifest = manifest
                    db.add(offer)
                    contact.offer_id = offer.id
                    if deployment.result_state == "pending":
                        deployment.result_state = "offered"
                    decision = "offered"
            else:
                latest = db.scalar(
                    select(Deployment)
                    .where(Deployment.device_id == device.id)
                    .order_by(Deployment.created_at.desc(), Deployment.id.desc())
                    .limit(1)
                )
                if latest and latest.control_state == "cancelled":
                    decision = "assignment_cancelled"
                    contact.deployment_id = latest.id
            assert decision is not None
            contact.decision = decision
            response = {
                "request_id": request_id,
                "server_time": now.isoformat(),
                "accepted_event_ids": [],
                "decision": decision,
                "ota": manifest,
            }
            # Validate the persisted response before committing its contact and offer.
            response = CheckInResponse.model_validate(response).model_dump(mode="json")
            db.add(
                RequestDedup(
                    device_id=device.id,
                    request_id=request_id,
                    body_digest=digest,
                    response=response,
                    created_at=now,
                    expires_at=now + timedelta(days=7),
                )
            )
        return response
