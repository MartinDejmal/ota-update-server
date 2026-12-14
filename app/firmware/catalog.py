"""Protected firmware catalogue and atomic administrative changes."""

import stat
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import UUID4
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session

from app.db.models import AdminCredential, Release
from app.errors import APIError
from app.firmware.schemas import ReleaseList, ReleaseResponse
from app.pagination import decode_cursor, encode_cursor
from app.schemas import Identifier, Reason, ReleasePatch
from app.security.audit import record_admin_change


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


def add_catalog_routes(router: APIRouter) -> None:
    @router.get("/releases", response_model=ReleaseList)
    def list_releases(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        product: Identifier | None = None,
        hardware_revision: Identifier | None = None,
        state: Literal["available", "withdrawn"] | None = None,
    ):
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
        with request.app.state.database.session() as db:
            releases = list(
                db.scalars(
                    query.order_by(Release.created_at.desc(), Release.id.desc()).limit(limit + 1)
                )
            )
            more = len(releases) > limit
            releases = releases[:limit]
            return {
                "items": [
                    release_response(r, request.app.state.storage.firmware_dir) for r in releases
                ],
                "next_cursor": encode_cursor(releases[-1].created_at, releases[-1].id)
                if more
                else None,
            }

    @router.get("/releases/{release_id}", response_model=ReleaseResponse)
    def release_detail(request: Request, release_id: UUID4):
        with request.app.state.database.session() as db:
            return release_response(
                get_release(db, release_id), request.app.state.storage.firmware_dir
            )

    @router.patch("/releases/{release_id}", response_model=ReleaseResponse)
    def patch_release(request: Request, release_id: UUID4, body: ReleasePatch):
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            release = get_release(db, release_id)
            if release.notes != body.notes:
                release.notes = body.notes
                credential = db.get(AdminCredential, 1)
                if credential is None:
                    raise APIError(401, "authentication_required")
                audit = record_admin_change(
                    db,
                    actor=credential.username,
                    action="release.notes",
                    object_type="release",
                    object_id=release.id,
                )
                audit.received_at = request.app.state.clock()
                audit.change_json = {"notes_changed": True}
        return release_response(release, request.app.state.storage.firmware_dir)

    @router.post("/releases/{release_id}/withdraw", response_model=ReleaseResponse)
    def withdraw_release(request: Request, release_id: UUID4, body: Reason):
        with request.app.state.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            release = get_release(db, release_id)
            if release.state != "withdrawn":
                release.state = "withdrawn"
                release.withdrawn_at = request.app.state.clock()
                credential = db.get(AdminCredential, 1)
                if credential is None:
                    raise APIError(401, "authentication_required")
                audit = record_admin_change(
                    db,
                    actor=credential.username,
                    action="release.withdraw",
                    object_type="release",
                    object_id=release.id,
                    reason=body.reason,
                )
                audit.received_at = request.app.state.clock()
                audit.change_json = {"state": "withdrawn"}
        return release_response(release, request.app.state.storage.firmware_dir)
