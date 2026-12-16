"""Release proposal validation and stable approval preconditions."""

import hashlib
import json
from typing import Any

from pydantic import UUID4
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Deployment, Release
from app.errors import APIError
from app.schemas import Hash, Input, Positive, ReleaseMetadata, ReleasePatch
from app.services.upload import PreparedRelease


class ImportPayload(Input):
    artifact_id: UUID4
    expected_sha256: Hash
    expected_size: Positive
    metadata: ReleaseMetadata


class NotesPayload(ReleasePatch):
    release_id: UUID4


class WithdrawPayload(Input):
    release_id: UUID4


PAYLOADS: dict[str, type[Input]] = {
    "release.import": ImportPayload,
    "release.set_notes": NotesPayload,
    "release.withdraw": WithdrawPayload,
}


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def release_row(db: Session, identifier: str) -> Release:
    row = db.get(Release, identifier, populate_existing=True)
    if row is None:
        raise APIError(404, "not_found")
    return row


def duplicate(db: Session, payload: dict) -> bool:
    metadata = payload["metadata"]
    return (
        db.scalar(
            select(Release.id).where(
                Release.product == metadata["product"], Release.build == metadata["build"]
            )
        )
        is not None
    )


def snapshot(db: Session, action: str, payload: dict) -> tuple[dict, str]:
    if action == "release.import":
        if duplicate(db, payload):
            raise APIError(409, "release_exists")
        impact = {key: value for key, value in payload["metadata"].items() if key != "notes"}
        impact.update(
            artifact_id=payload["artifact_id"],
            sha256=payload["expected_sha256"],
            size=payload["expected_size"],
        )
        return impact, fingerprint(payload)
    release = release_row(db, payload["release_id"])
    if action == "release.withdraw" and release.state == "withdrawn":
        raise APIError(409, "release_unavailable")
    impact = {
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
            "state",
        )
    }
    impact.update(release_id=release.id, sha256=release.artifact_sha256)
    if action == "release.withdraw":
        assignments = list(
            db.scalars(
                select(Deployment.id)
                .where(Deployment.release_id == release.id, Deployment.control_state == "active")
                .order_by(Deployment.id)
            )
        )
        impact.update(active_deployment_ids=assignments, active_deployment_count=len(assignments))
    conditions: dict[str, Any] = {"impact": impact, "payload": payload}
    if action == "release.set_notes":
        conditions["notes_hash"] = fingerprint(release.notes)
    return impact, fingerprint(conditions)


def preparation_matches(payload: dict, prepared: PreparedRelease) -> bool:
    return (
        prepared.sha256 == payload["expected_sha256"]
        and prepared.size == payload["expected_size"]
        and prepared.metadata.model_dump(mode="json") == payload["metadata"]
        and prepared.storage_key == prepared.sha256 + ".bin"
    )
