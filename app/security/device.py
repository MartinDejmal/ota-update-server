"""Device credentials for the v1 OTA routes."""

import secrets
from hashlib import sha256

from fastapi.security import HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Device
from app.errors import APIError

device_bearer = HTTPBearer(scheme_name="DeviceBearer", auto_error=False)


def new_device_token() -> str:
    return secrets.token_urlsafe(32)


def device_token_digest(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


def authenticate_device(authorization: str | None, session: Session) -> Device:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and len(token) == 43 and token.isascii():
        device = session.scalar(
            select(Device)
            .where(Device.token_digest == device_token_digest(token))
            .execution_options(populate_existing=True)
        )
        if device is not None:
            return device
    raise APIError(401, "authentication_required", headers={"WWW-Authenticate": "Bearer"})
