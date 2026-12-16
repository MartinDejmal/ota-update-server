"""Release catalogue queries and mutations independent of HTTP."""

import stat
from datetime import datetime
from pathlib import Path

from pydantic import UUID4
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db.models import Release
from app.errors import APIError
from app.pagination import decode_cursor, encode_cursor
from app.security.audit import record_admin_change
from app.services import Actor


def release_availability(directory: Path, release: Release) -> str:
    """Use before offers, starts and downloads, without mutating release history."""
    if release.state == "withdrawn":
        return "withdrawn"
    if release.state != "available":
        return "invalid"
    if release.integrity_status not in (None, "unchecked", "ok"):
        return release.integrity_status
    key = f"{release.artifact_sha256}.bin"
    if (
        len(release.artifact_sha256) != 64
        or any(c not in "0123456789abcdef" for c in release.artifact_sha256)
        or release.storage_key != key
    ):
        return "invalid"
    try:
        info = (directory / key).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != release.size:
            return "invalid"
        with (directory / key).open("rb"):
            pass
        return "available"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


def release_response(release: Release, directory: Path) -> dict:
    availability = release_availability(directory, release)
    return {
        key: getattr(release, key)
        for key in (
            "id",
            "product",
            "hardware_revision",
            "chip",
            "ota_layout",
            "signing_profile",
            "build",
            "version",
            "size",
            "notes",
            "state",
            "created_at",
            "withdrawn_at",
        )
    } | {
        "sha256": release.artifact_sha256,
        "availability": availability,
        "available": availability == "available",
        "image_metadata": release.image_metadata,
        "integrity_status": release.integrity_status,
        "integrity_checked_at": release.integrity_checked_at,
        "integrity_reason": release.integrity_reason,
    }


def get_release(db: Session, release_id: UUID4) -> Release:
    release = db.get(Release, str(release_id))
    if release is None:
        raise APIError(404, "not_found")
    return release


def list_releases(
    db: Session,
    directory: Path,
    *,
    limit: int = 50,
    cursor: str | None = None,
    product: str | None = None,
    hardware_revision: str | None = None,
    state: str | None = None,
) -> dict:
    query = select(Release)
    for field, value in (
        (Release.product, product),
        (Release.hardware_revision, hardware_revision),
        (Release.state, state),
    ):
        if value is not None:
            query = query.where(field == value)
    if cursor:
        created_at, identifier = decode_cursor(cursor)
        query = query.where(
            or_(
                Release.created_at < created_at,
                and_(Release.created_at == created_at, Release.id < identifier),
            )
        )
    releases = list(
        db.scalars(query.order_by(Release.created_at.desc(), Release.id.desc()).limit(limit + 1))
    )
    more = len(releases) > limit
    releases = releases[:limit]
    return {
        "items": [release_response(release, directory) for release in releases],
        "next_cursor": encode_cursor(releases[-1].created_at, releases[-1].id) if more else None,
    }


def patch_release(
    db: Session,
    release_id: UUID4,
    *,
    notes: str,
    actor: Actor,
    now: datetime,
    audit_context: dict | None = None,
) -> Release:
    release = get_release(db, release_id)
    if release.notes != notes:
        release.notes = notes
        audit = record_admin_change(
            db,
            actor=actor.name,
            action="release.notes",
            object_type="release",
            object_id=release.id,
            change={"notes_changed": True, **(audit_context or {})},
        )
        audit.received_at = now
    return release


def withdraw_release(
    db: Session,
    release_id: UUID4,
    *,
    reason: str,
    actor: Actor,
    now: datetime,
    audit_context: dict | None = None,
) -> Release:
    release = get_release(db, release_id)
    if release.state != "withdrawn":
        release.state = "withdrawn"
        release.withdrawn_at = now
        audit = record_admin_change(
            db,
            actor=actor.name,
            action="release.withdraw",
            object_type="release",
            object_id=release.id,
            reason=reason,
            change={"state": "withdrawn", **(audit_context or {})},
        )
        audit.received_at = now
    return release
