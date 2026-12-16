"""Prepare immutable firmware artifacts and register releases in caller transactions."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Release
from app.errors import APIError
from app.firmware.artifacts import publish_artifact, validate_artifact
from app.schemas import ReleaseMetadata
from app.security.audit import record_admin_change
from app.services import Actor


@dataclass(frozen=True)
class PreparedRelease:
    metadata: ReleaseMetadata
    sha256: str
    size: int
    storage_key: str
    image_metadata: dict


def prepare_release(
    path: Path, directory: Path, metadata: ReleaseMetadata, *, sha256: str, size: int
) -> PreparedRelease:
    """Validate and publish a closed local staging file outside the database lock."""
    image_metadata = validate_artifact(path, metadata)
    destination = directory / f"{sha256}.bin"
    publish_artifact(path, destination, sha256)
    return PreparedRelease(metadata, sha256, size, destination.name, image_metadata)


def register_release(
    db: Session,
    prepared: PreparedRelease,
    *,
    actor: Actor,
    now: datetime,
    audit_context: dict | None = None,
) -> dict:
    """Register a published artifact and its audit without committing the caller's transaction."""
    metadata = prepared.metadata
    if db.scalar(
        select(Release).where(Release.product == metadata.product, Release.build == metadata.build)
    ):
        raise APIError(409, "release_exists")
    release = Release(
        id=str(uuid4()),
        artifact_sha256=prepared.sha256,
        size=prepared.size,
        storage_key=prepared.storage_key,
        image_metadata=prepared.image_metadata,
        created_at=now,
        **metadata.model_dump(),
    )
    db.add(release)
    audit = record_admin_change(
        db,
        actor=actor.name,
        action="release.create",
        object_type="release",
        object_id=release.id,
        change={
            "build": release.build,
            "product": release.product,
            "sha256": prepared.sha256,
            "size": prepared.size,
            **(audit_context or {}),
        },
    )
    audit.received_at = now
    db.flush()
    return {"id": release.id, "sha256": prepared.sha256, "size": prepared.size}
