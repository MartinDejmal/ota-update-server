"""Administrative registration and credential lifecycle for stations."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Query, Request, Response
from pydantic import UUID4, BaseModel
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session

from app.db.models import AdminCredential, Device, Release
from app.errors import APIError
from app.pagination import decode_cursor, encode_cursor
from app.schemas import DeviceCreate, Identifier
from app.security.audit import record_admin_change
from app.security.device import device_token_digest, new_device_token


class ObservedFirmware(BaseModel):
    build: int
    sha256: str | None


class ConfirmedFirmware(BaseModel):
    release_id: UUID4
    build: int
    version: str
    sha256: str
    confirmed_at: datetime | None


class DeviceResponse(BaseModel):
    id: UUID4
    name: str
    product: str
    hardware_revision: str
    chip: str
    ota_layout: str
    signing_profile: str
    min_ota_battery_mv: int | None
    created_at: datetime
    last_seen_at: datetime | None
    contact_state: Literal["never_seen", "online", "offline"]
    credentials_active: bool
    battery_mv: int | None
    rssi: int | None
    ota_slot_size: int | None
    observed_firmware: ObservedFirmware | None
    last_confirmed_firmware: ConfirmedFirmware | None


class DeviceList(BaseModel):
    items: list[DeviceResponse]
    next_cursor: str | None


class DeviceCredentials(BaseModel):
    id: UUID4
    token: str


def device_response(device: Device, session: Session, now: datetime) -> dict:
    if device.last_seen_at is None:
        contact_state = "never_seen"
    elif device.last_seen_at < now - timedelta(minutes=60):
        contact_state = "offline"
    else:
        contact_state = "online"
    result = {
        key: getattr(device, key)
        for key in (
            "id",
            "name",
            "product",
            "hardware_revision",
            "chip",
            "ota_layout",
            "signing_profile",
            "min_ota_battery_mv",
            "created_at",
            "last_seen_at",
            "battery_mv",
            "rssi",
            "ota_slot_size",
        )
    }
    confirmed = (
        session.get(Release, device.last_confirmed_release_id)
        if device.last_confirmed_release_id
        else None
    )
    result.update(
        contact_state=contact_state,
        credentials_active=device.token_digest is not None,
        observed_firmware=(
            {"build": device.observed_build, "sha256": device.observed_artifact_sha256}
            if device.observed_build is not None
            else None
        ),
        last_confirmed_firmware=(
            {
                "release_id": confirmed.id,
                "build": confirmed.build,
                "version": confirmed.version,
                "sha256": confirmed.artifact_sha256,
                "confirmed_at": device.last_confirmed_at,
            }
            if confirmed
            else None
        ),
    )
    return result


def get_device(session: Session, device_id: UUID4) -> Device:
    device = session.get(Device, str(device_id))
    if device is None:
        raise APIError(404, "not_found")
    return device


def audit_device(session: Session, request: Request, device: Device, action: str) -> None:
    credential = session.get(AdminCredential, 1)
    if credential is None:
        raise APIError(401, "authentication_required")
    audit = record_admin_change(
        session,
        actor=credential.username,
        action=action,
        object_type="device",
        object_id=device.id,
    )
    audit.received_at = request.app.state.clock()


def add_device_admin_routes(router: APIRouter) -> None:
    @router.post("/devices", status_code=201, response_model=DeviceCredentials)
    def create_device(body: DeviceCreate, request: Request):
        token = new_device_token()
        with request.app.state.database.session() as session, session.begin():
            session.execute(text("BEGIN IMMEDIATE"))
            device = Device(
                id=str(uuid4()),
                token_digest=device_token_digest(token),
                created_at=request.app.state.clock(),
                **body.model_dump(),
            )
            session.add(device)
            audit_device(session, request, device, "device.create")
        return {"id": device.id, "token": token}

    @router.get("/devices", response_model=DeviceList)
    def list_devices(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        product: Identifier | None = None,
        state: Literal["never_seen", "online", "offline"] | None = None,
    ):
        now = request.app.state.clock()
        query = select(Device)
        if product is not None:
            query = query.where(Device.product == product)
        if state == "never_seen":
            query = query.where(Device.last_seen_at.is_(None))
        elif state == "online":
            query = query.where(Device.last_seen_at >= now - timedelta(minutes=60))
        elif state == "offline":
            query = query.where(Device.last_seen_at < now - timedelta(minutes=60))
        if cursor:
            created_at, identifier = decode_cursor(cursor)
            query = query.where(
                or_(
                    Device.created_at < created_at,
                    and_(
                        Device.created_at == created_at,
                        Device.id < identifier,
                    ),
                )
            )
        with request.app.state.database.session() as session:
            rows = list(
                session.scalars(
                    query.order_by(
                        Device.created_at.desc(),
                        Device.id.desc(),
                    ).limit(limit + 1)
                )
            )
            more = len(rows) > limit
            rows = rows[:limit]
            return {
                "items": [device_response(device, session, now) for device in rows],
                "next_cursor": encode_cursor(rows[-1].created_at, rows[-1].id) if more else None,
            }

    @router.get("/devices/{device_id}", response_model=DeviceResponse)
    def detail_device(device_id: UUID4, request: Request):
        with request.app.state.database.session() as session:
            return device_response(
                get_device(session, device_id), session, request.app.state.clock()
            )

    @router.post("/devices/{device_id}/rotate-token", response_model=DeviceCredentials)
    def rotate_token(device_id: UUID4, request: Request):
        token = new_device_token()
        with request.app.state.database.session() as session, session.begin():
            session.execute(text("BEGIN IMMEDIATE"))
            device = get_device(session, device_id)
            device.token_digest = device_token_digest(token)
            audit_device(session, request, device, "device.rotate_token")
        return {"id": device.id, "token": token}

    @router.post("/devices/{device_id}/revoke-token", status_code=204)
    def revoke_token(device_id: UUID4, request: Request):
        with request.app.state.database.session() as session, session.begin():
            session.execute(text("BEGIN IMMEDIATE"))
            device = get_device(session, device_id)
            if device.token_digest is not None:
                device.token_digest = None
                audit_device(session, request, device, "device.revoke_token")
        return Response(status_code=204)
