"""Read-only, bounded device timeline over persisted evidence sources."""

import base64
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import UUID4, AwareDatetime
from sqlalchemy import and_, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.db.models import (
    Attempt,
    CheckIn,
    Deployment,
    Device,
    DownloadRequest,
    FirmwareObservation,
    Offer,
    OtaEvent,
    Release,
)
from app.errors import APIError

HistoryKind = Literal[
    "check_in", "offer", "firmware_observation", "attempt", "download", "ota_event"
]
SOURCES: dict[str, tuple[Any, Any]] = {
    "check_in": (CheckIn, CheckIn.received_at),
    "offer": (Offer, Offer.created_at),
    "firmware_observation": (FirmwareObservation, FirmwareObservation.received_at),
    "attempt": (Attempt, Attempt.started_at),
    "download": (DownloadRequest, DownloadRequest.requested_at),
    "ota_event": (OtaEvent, OtaEvent.received_at),
}


def _encode_cursor(time: datetime, kind: str, identifier: str) -> str:
    data = json.dumps([1, time.isoformat(), kind, identifier], separators=(",", ":"))
    return base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str, str]:
    try:
        if len(cursor) > 512:
            raise ValueError
        data = json.loads(
            base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        if not isinstance(data, list) or len(data) != 4 or data[0] != 1:
            raise ValueError
        if not all(isinstance(value, str) for value in data[1:]):
            raise ValueError
        time = datetime.fromisoformat(data[1])
        identifier = UUID(data[3])
        if time.tzinfo is None or data[2] not in SOURCES or str(identifier) != data[3]:
            raise ValueError
        return time.astimezone(UTC), data[2], data[3]
    except (ValueError, TypeError, OverflowError, RecursionError, KeyError):
        raise APIError(422, "invalid_cursor") from None


def _firmware_match(column, release: Release):
    return and_(
        func.json_extract(column, "$.build") == release.build,
        func.json_extract(column, "$.sha256") == release.artifact_sha256,
    )


def get_history(
    session: Session,
    device_id: str,
    *,
    kind: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    release_id: str | None = None,
    deployment_id: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict:
    """Return descending server-time evidence, never scanning rows into Python.

    Boundaries are inclusive UTC instants. Equal times use kind then source UUID,
    so IDs stay unique even when different tables contain the same UUID.
    """
    # SQLite's legacy transaction mode does not BEGIN for SELECT. Hold a real
    # read snapshot across the key selection and subsequent page hydration.
    connection = session.connection()
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN")
    device = session.get(Device, device_id)
    if device is None:
        raise APIError(404, "not_found")
    if kind is not None and kind not in SOURCES or not 1 <= limit <= 100:
        raise APIError(422, "invalid_history_filter")
    for boundary in (since, until):
        if boundary is not None and boundary.tzinfo is None:
            raise APIError(422, "invalid_history_filter")
    if since is not None and until is not None and since > until:
        raise APIError(422, "invalid_history_filter")
    position = _decode_cursor(cursor) if cursor else None
    release = session.get(Release, str(release_id)) if release_id else None
    if release_id and (release is None or release.product != device.product):
        return {"items": [], "next_cursor": None}
    branches = []
    for source_kind, (model, time) in SOURCES.items():
        if kind is not None and kind != source_kind:
            continue
        query = select(
            time.label("server_time"),
            literal(source_kind).label("kind"),
            model.id.label("source_id"),
        )
        if source_kind in {"download", "ota_event"}:
            query = (
                query.join(Attempt, model.attempt_id == Attempt.id)
                .join(Deployment, Attempt.deployment_id == Deployment.id)
                .where(Attempt.device_id == device_id)
            )
        elif source_kind == "offer":
            query = query.join(Deployment, Offer.deployment_id == Deployment.id).where(
                Deployment.device_id == device_id
            )
        elif source_kind in {"check_in", "attempt"}:
            query = query.outerjoin(Deployment, model.deployment_id == Deployment.id).where(
                model.device_id == device_id
            )
        else:
            query = query.where(FirmwareObservation.device_id == device_id)
            if deployment_id:
                query = query.join(CheckIn, FirmwareObservation.check_in_id == CheckIn.id)
        if release is not None:
            if source_kind == "firmware_observation":
                query = query.where(
                    or_(
                        _firmware_match(FirmwareObservation.previous_firmware, release),
                        _firmware_match(FirmwareObservation.firmware, release),
                    )
                )
            elif source_kind == "check_in":
                query = query.where(
                    or_(
                        Deployment.release_id == release.id,
                        _firmware_match(CheckIn.firmware, release),
                    )
                )
            else:
                query = query.where(Deployment.release_id == release.id)
        if deployment_id:
            column = (
                CheckIn.deployment_id if source_kind == "firmware_observation" else Deployment.id
            )
            query = query.where(column == str(deployment_id))
        if since is not None:
            query = query.where(time >= since)
        if until is not None:
            query = query.where(time <= until)
        if position:
            stamp, source, identifier = position
            query = query.where(
                or_(
                    time < stamp,
                    and_(time == stamp, literal(source_kind) < source),
                    and_(time == stamp, literal(source_kind) == source, model.id < identifier),
                )
            )
        # Bound each source as well as the merge. The indexed source order lets
        # SQLite stop early even for a station with years of retained evidence.
        bounded = query.order_by(time.desc(), model.id.desc()).limit(limit + 1).subquery()
        branches.append(select(bounded))
    timeline = union_all(*branches).subquery()
    rows = session.execute(
        select(timeline)
        .order_by(
            timeline.c.server_time.desc(), timeline.c.kind.desc(), timeline.c.source_id.desc()
        )
        .limit(limit + 1)
    ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    # Hydrate just the selected page, in batches; dedup and credentials are never read.
    records: dict[tuple[str, str], Any] = {}
    record: Any
    for source_kind, (model, _) in SOURCES.items():
        identifiers = [row.source_id for row in rows if row.kind == source_kind]
        if identifiers:
            for record in session.scalars(select(model).where(model.id.in_(identifiers))):
                records[(source_kind, record.id)] = record
    attempt_ids = {
        record.attempt_id
        for (source_kind, _), record in records.items()
        if source_kind in {"download", "ota_event"}
    }
    attempts = (
        {
            record.id: record
            for record in session.scalars(select(Attempt).where(Attempt.id.in_(attempt_ids)))
        }
        if attempt_ids
        else {}
    )
    attempts.update(
        {
            record.id: record
            for (source_kind, _), record in records.items()
            if source_kind == "attempt"
        }
    )
    deployment_ids = {
        record.deployment_id
        for record in [*records.values(), *attempts.values()]
        if hasattr(record, "deployment_id") and record.deployment_id is not None
    }
    deployments = (
        {
            record.id: record
            for record in session.scalars(
                select(Deployment).where(Deployment.id.in_(deployment_ids))
            )
        }
        if deployment_ids
        else {}
    )
    items = [
        _item(records[(row.kind, row.source_id)], row.kind, device_id, attempts, deployments)
        for row in rows
    ]
    next_cursor = (
        _encode_cursor(rows[-1].server_time, rows[-1].kind, rows[-1].source_id) if more else None
    )
    return {"items": items, "next_cursor": next_cursor}


def _item(row, kind: str, device_id: str, attempts: dict, deployments: dict) -> dict:
    result = {
        "id": f"{kind}:{row.id}",
        "source_id": row.id,
        "kind": kind,
        "device_id": device_id,
        "server_time": getattr(row, SOURCES[kind][1].key),
        "occurred_at": None,
        "deployment_id": None,
        "release_id": None,
        "offer_id": None,
        "attempt_id": None,
        "check_in_id": None,
        "from_firmware": None,
        "to_firmware": None,
        "running_firmware": None,
        "status": None,
        "error_code": None,
        "decision": None,
    }
    attempt = (
        row
        if kind == "attempt"
        else (attempts[row.attempt_id] if kind in {"download", "ota_event"} else None)
    )
    if attempt:
        result.update(
            attempt_id=attempt.id,
            deployment_id=attempt.deployment_id,
            offer_id=attempt.offer_id,
            from_firmware=attempt.from_firmware,
            to_firmware=attempt.to_firmware,
        )
    elif kind in {"offer", "check_in"}:
        result["deployment_id"] = row.deployment_id
    if result["deployment_id"]:
        deployment = deployments[result["deployment_id"]]
        result["release_id"] = deployment.release_id
    if kind == "check_in":
        result.update(
            check_in_id=row.id,
            offer_id=row.offer_id,
            decision=row.decision,
            running_firmware=row.firmware,
            request_id=row.request_id,
            battery_mv=row.battery_mv,
            rssi=row.rssi,
            reset_reason=row.reset_reason,
            ota_slot_size=row.ota_slot_size,
        )
    elif kind == "offer":
        manifest = row.manifest
        result.update(
            offer_id=row.id,
            check_in_id=row.check_in_id,
            status="offered",
            from_firmware=row.from_firmware,
            to_firmware={key: manifest.get(key) for key in ("build", "version", "sha256")},
            expires_at=row.expires_at,
        )
    elif kind == "firmware_observation":
        result.update(
            check_in_id=row.check_in_id,
            from_firmware=row.previous_firmware,
            to_firmware=row.firmware,
            status="observed",
        )
    elif kind == "attempt":
        result.update(status="started", current_status=row.status, closed_at=row.closed_at)
    elif kind == "download":
        result.update(
            status="download_requested",
            finished_at=row.finished_at,
            http_status=row.http_status,
            bytes_sent=row.bytes_sent,
        )
    elif kind == "ota_event":
        result.update(
            status=row.status,
            occurred_at=row.occurred_at,
            sequence=row.sequence,
            running_firmware=row.running_firmware,
            error_code=row.error_code,
            diagnostic=row.diagnostic,
        )
    return result


def add_history_routes(router: APIRouter) -> None:
    @router.get("/devices/{device_id}/history")
    def history(
        device_id: UUID4,
        request: Request,
        kind: HistoryKind | None = None,
        since: AwareDatetime | None = None,
        until: AwareDatetime | None = None,
        release_id: UUID4 | None = None,
        deployment_id: UUID4 | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ):
        with request.app.state.database.session() as session:
            return get_history(
                session,
                str(device_id),
                kind=kind,
                since=since,
                until=until,
                release_id=str(release_id) if release_id else None,
                deployment_id=str(deployment_id) if deployment_id else None,
                limit=limit,
                cursor=cursor,
            )
