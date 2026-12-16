"""Station reads and credential changes in a caller-owned session."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from pydantic import UUID4, BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db.models import Device, Release
from app.errors import APIError
from app.pagination import decode_cursor, encode_cursor
from app.schemas import DeviceCreate
from app.security.audit import record_admin_change
from app.security.device import device_token_digest, new_device_token
from app.services import Actor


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


def get_device(session: Session, device_id: UUID4 | str) -> Device:
    device = session.get(Device, str(device_id))
    if device is None:
        raise APIError(404, "not_found")
    return device


def audit_device(
    session: Session, actor: Actor, device: Device, action: str, now: datetime
) -> None:
    audit = record_admin_change(
        session, actor=actor.name, action=action, object_type="device", object_id=device.id
    )
    audit.received_at = now


def create_device(session: Session, body: DeviceCreate, *, actor: Actor, now: datetime) -> dict:
    token = new_device_token()
    device = Device(
        id=str(uuid4()),
        token_digest=device_token_digest(token),
        created_at=now,
        **body.model_dump(),
    )
    session.add(device)
    audit_device(session, actor, device, "device.create", now)
    return {"id": device.id, "token": token}


def rotate_token(session: Session, device_id: UUID4 | str, *, actor: Actor, now: datetime) -> dict:
    token = new_device_token()
    device = get_device(session, device_id)
    device.token_digest = device_token_digest(token)
    audit_device(session, actor, device, "device.rotate_token", now)
    return {"id": device.id, "token": token}


def revoke_token(session: Session, device_id: UUID4 | str, *, actor: Actor, now: datetime) -> None:
    device = get_device(session, device_id)
    if device.token_digest is not None:
        device.token_digest = None
        audit_device(session, actor, device, "device.revoke_token", now)


def list_devices(
    session: Session,
    *,
    now: datetime,
    limit: int = 50,
    cursor: str | None = None,
    product: str | None = None,
    state: Literal["never_seen", "online", "offline"] | None = None,
) -> dict:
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


def detail_device(session: Session, device_id: UUID4 | str, *, now: datetime) -> dict:
    return device_response(get_device(session, device_id), session, now)
