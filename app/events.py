"""Atomic OTA evidence ingestion shared by contacts and immediate batches."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Request, Security
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import UUID4, BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models import Attempt, Deployment, Device, OtaEvent
from app.errors import APIError
from app.policy import expire_attempts
from app.schemas import ErrorResponse, Event, EventBatch
from app.security.device import authenticate_device, device_bearer

TERMINAL = {"confirmed", "failed", "rolled_back"}


class EventAck(BaseModel):
    accepted_event_ids: list[UUID4]


def _identity(firmware: dict) -> tuple:
    return firmware.get("build"), firmware.get("sha256")


def _project(db: Session, device: Device, attempt: Attempt) -> None:
    deployment = db.get(Deployment, attempt.deployment_id)
    assert deployment is not None
    confirmed = db.scalar(
        select(Attempt)
        .where(Attempt.deployment_id == deployment.id, Attempt.status == "confirmed")
        .order_by(Attempt.started_at.desc(), Attempt.id.desc())
        .limit(1)
    )
    if confirmed:
        deployment.result_state = "confirmed"
        deployment.confirmed_at = confirmed.closed_at
        if deployment.control_state == "active":
            deployment.control_state = "completed"
    else:
        latest = db.scalar(
            select(Attempt)
            .where(Attempt.deployment_id == deployment.id)
            .order_by(Attempt.started_at.desc(), Attempt.id.desc())
            .limit(1)
        )
        assert latest is not None
        deployment.result_state = latest.status

    latest_confirmed = db.scalar(
        select(Attempt)
        .where(Attempt.device_id == device.id, Attempt.status == "confirmed")
        .order_by(Attempt.started_at.desc(), Attempt.id.desc())
        .limit(1)
    )
    if latest_confirmed:
        confirmed_deployment = db.get(Deployment, latest_confirmed.deployment_id)
        assert confirmed_deployment is not None
        device.last_confirmed_release_id = confirmed_deployment.release_id
        device.last_confirmed_at = latest_confirmed.closed_at


def accept_events(db: Session, device: Device, events: list[Event], now: datetime) -> list[str]:
    """Accept evidence inside the caller's transaction; any error rolls it all back."""
    accepted = []
    for event in events:
        attempt = db.get(Attempt, str(event.attempt_id))
        if attempt is None or attempt.device_id != device.id:
            raise APIError(404, "attempt_not_found")
        content = event.model_dump(mode="json")
        if event.occurred_at is not None:
            content["occurred_at"] = event.occurred_at.astimezone(UTC).isoformat()
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        event_id = str(event.event_id)
        existing = db.get(OtaEvent, event_id)
        sequence_event = db.scalar(
            select(OtaEvent).where(
                OtaEvent.attempt_id == attempt.id, OtaEvent.sequence == event.sequence
            )
        )
        if existing or sequence_event:
            if any(
                item.body_digest != digest
                for item in (existing, sequence_event)
                if item is not None
            ):
                raise APIError(409, "event_conflict")
            accepted.append(event_id)
            continue

        running = event.running_firmware.model_dump(mode="json")
        expected = (
            [attempt.to_firmware]
            if event.status == "confirmed"
            else [attempt.from_firmware]
            if event.status == "rolled_back"
            else [attempt.from_firmware, attempt.to_firmware]
        )
        if _identity(running) not in [_identity(item) for item in expected]:
            raise APIError(409, "firmware_mismatch")

        final = db.scalar(
            select(OtaEvent)
            .where(OtaEvent.attempt_id == attempt.id, OtaEvent.status.in_(TERMINAL))
            .order_by(OtaEvent.sequence.desc())
            .limit(1)
        )
        if event.status in TERMINAL:
            if attempt.status in TERMINAL and (
                attempt.status != event.status or attempt.error_code != event.error_code
            ):
                raise APIError(409, "terminal_conflict")
            intermediate = db.scalar(
                select(OtaEvent)
                .where(
                    OtaEvent.attempt_id == attempt.id,
                    OtaEvent.status == "image_verified",
                    OtaEvent.sequence >= event.sequence,
                )
                .limit(1)
            )
            if intermediate:
                raise APIError(409, "sequence_conflict")
            if attempt.status not in TERMINAL:
                attempt.status = event.status
                attempt.error_code = event.error_code
                attempt.closed_at = now
        elif final and event.sequence >= final.sequence:
            raise APIError(409, "sequence_conflict")
        elif attempt.status == "started":
            attempt.status = "image_verified"

        attempt.max_sequence = max(attempt.max_sequence, event.sequence)
        attempt.last_activity_at = now
        db.add(
            OtaEvent(
                id=event_id,
                attempt_id=attempt.id,
                sequence=event.sequence,
                body_digest=digest,
                status=event.status,
                running_firmware=running,
                occurred_at=event.occurred_at,
                received_at=now,
                error_code=event.error_code,
                diagnostic=event.diagnostic,
            )
        )
        db.flush()
        _project(db, device, attempt)
        accepted.append(event_id)
    return accepted


def add_event_routes(router: APIRouter) -> None:
    @router.post(
        "/ota-events",
        response_model=EventAck,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    def ota_events(
        body: EventBatch,
        request: Request,
        auth: Annotated[HTTPAuthorizationCredentials | None, Security(device_bearer)],
    ):
        authorization = f"{auth.scheme} {auth.credentials}" if auth else None
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            now = request.app.state.clock()
            device = authenticate_device(authorization, db)
            request.state.device_id = device.id
            request.state.attempt_ids = [str(event.attempt_id) for event in body.events]
            expire_attempts(db, device.id, request.app.state.settings, now)
            accepted = accept_events(db, device, body.events, now)
        return {"accepted_event_ids": accepted}
