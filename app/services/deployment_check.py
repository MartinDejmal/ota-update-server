"""Pure assignment assessment with the stricter MCP pilot prerequisites."""

from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.services.deployments import COMPATIBILITY, assignment_check


def check(db: Session, device_id: str, release_id: str, directory: Path) -> dict[str, Any]:
    device, release, web_reason = assignment_check(db, UUID(device_id), UUID(release_id), directory)
    credentials_active = device.token_digest is not None
    reason = web_reason
    if reason is None and not credentials_active:
        reason = "credentials_inactive"
    if reason is None and device.ota_slot_size is None:
        reason = "ota_slot_size_unknown"
    return {
        "allowed": reason is None,
        "reason": reason,
        "web_reason": web_reason,
        "credentials_active": credentials_active,
        "ota_slot_size": device.ota_slot_size,
        "device_id": device.id,
        "release_id": release.id,
        "current_build": device.observed_build,
        "current_sha256": device.observed_artifact_sha256,
        "target_build": release.build,
        "target_sha256": release.artifact_sha256,
        "size": release.size,
        **{field: getattr(release, field) for field in COMPATIBILITY},
    }
