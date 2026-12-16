"""Durable device proposals; all writes belong to the caller's writer transaction."""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import UUID4, TypeAdapter, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Deployment, Device, MCPChange
from app.errors import APIError
from app.mcp_server.context import CHANGE_SCOPES, Principal
from app.schemas import DeviceCreate
from app.security.audit import record_admin_change
from app.services import Actor, catalog, deployment_changes, deployments, release_changes, upload
from app.services.upload import PreparedRelease

SCOPES = {
    "deployment.create": CHANGE_SCOPES["ota_deployment_create"],
    "deployment.cancel": CHANGE_SCOPES["ota_deployment_cancel"],
    "deployment.retry": CHANGE_SCOPES["ota_deployment_retry"],
    "device.create": CHANGE_SCOPES["ota_device_create"],
    "device.revoke_token": CHANGE_SCOPES["ota_device_revoke_token"],
    "release.import": CHANGE_SCOPES["ota_release_import"],
    "release.set_notes": CHANGE_SCOPES["ota_release_set_notes"],
    "release.withdraw": CHANGE_SCOPES["ota_release_withdraw"],
}
_UUID4 = TypeAdapter(UUID4)


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def principal_key(principal: Principal) -> str:
    return _hash([principal.issuer, principal.subject])


def effective_status(change: MCPChange, now: datetime) -> str:
    return "expired" if change.status == "pending" and change.expires_at <= now else change.status


def can_access(change: MCPChange, principal: Principal) -> bool:
    """Check ownership and current policy against retained non-secret object identity."""
    if (
        change.principal_key != principal_key(principal)
        or change.client_key != principal.client_id
        or change.action not in SCOPES
        or not SCOPES[change.action] <= principal.scopes
    ):
        return False
    if change.action.startswith("release."):
        return (principal.products is None or change.product in principal.products) and (
            change.action != "release.withdraw"
            or (principal.products is None and principal.device_ids is None)
        )
    if change.action == "device.create":
        return principal.products is None or change.product in principal.products
    return (principal.device_ids is None or change.device_id in principal.device_ids) and (
        principal.products is None or change.product in principal.products
    )


def _reason(value: str | None) -> str:
    value = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(value) <= 256:
        raise APIError(422, "validation_error")
    return value


def _normalize(action: str, payload: dict) -> dict:
    try:
        if action in deployment_changes.PAYLOADS:
            return (
                deployment_changes.PAYLOADS[action].model_validate(payload).model_dump(mode="json")
            )
        if action in release_changes.PAYLOADS:
            return release_changes.PAYLOADS[action].model_validate(payload).model_dump(mode="json")
        if action == "device.create":
            return DeviceCreate.model_validate(payload).model_dump(mode="json")
        if action == "device.revoke_token" and set(payload) == {"device_id"}:
            return {"device_id": str(_UUID4.validate_python(payload["device_id"]))}
    except (ValidationError, TypeError, ValueError):
        pass
    raise APIError(422, "validation_error")


def _device(db: Session, device_id: str) -> Device:
    device = db.get(Device, device_id, populate_existing=True)
    if device is None:
        raise APIError(404, "not_found")
    return device


def _assignment(db: Session, device: Device) -> str | None:
    return db.scalar(
        select(Deployment.id).where(
            Deployment.device_id == device.id,
            Deployment.control_state == "active",
        )
    )


def _precondition(db: Session, device: Device) -> str:
    return _hash(
        [device.id, device.name, device.product, device.token_digest, _assignment(db, device)]
    )


def _audit(
    db: Session,
    change: MCPChange,
    actor: str,
    action: str,
    now: datetime,
    reason: str | None = None,
    device_id: str | None = None,
    **extra: Any,
) -> None:
    audit = record_admin_change(
        db,
        actor=actor,
        action=action,
        object_type="device" if device_id else "mcp_change",
        object_id=device_id or change.id,
        reason=reason,
        change={
            "change_id": change.id,
            "principal_key": change.principal_key,
            "subject": change.subject,
            "client_id": change.client_key,
            "request_id": change.request_id,
            "trace_id": change.trace_id,
            "action": change.action,
            **extra,
        },
    )
    audit.received_at = now


def propose(
    db: Session,
    principal: Principal,
    action: str,
    request_id: str,
    reason: str,
    payload: dict,
    trace_id: str,
    now: datetime,
    settings: Settings | None = None,
) -> MCPChange:
    reason = _reason(reason)
    if principal.expires_at is not None and principal.expires_at <= now:
        raise APIError(403, "forbidden")
    try:
        request_id = str(_UUID4.validate_python(request_id))
    except ValidationError:
        raise APIError(422, "validation_error") from None
    if action not in SCOPES or not SCOPES[action] <= principal.scopes:
        raise APIError(403, "forbidden")
    normalized = _normalize(action, payload)
    digest = _hash({"action": action, "payload": normalized, "reason": reason})
    previous = db.scalar(
        select(MCPChange).where(
            MCPChange.principal_key == principal_key(principal),
            MCPChange.client_key == principal.client_id,
            MCPChange.request_id == request_id,
        )
    )
    if previous is not None:
        if not can_access(previous, principal):
            raise APIError(403, "forbidden")
        if previous.request_hash != digest:
            raise APIError(409, "idempotency_conflict")
    candidate = previous or MCPChange(
        principal_key=principal_key(principal),
        client_key=principal.client_id,
        action=action,
        payload_json=normalized,
        product=normalized.get("product", ""),
        device_id=normalized.get("device_id"),
    )
    if action.startswith("deployment."):
        device, release, _ = deployment_changes.rows(db, action, normalized)
        if (principal.device_ids is not None and device.id not in principal.device_ids) or (
            principal.products is not None
            and (
                device.product not in principal.products
                or release.product not in principal.products
            )
        ):
            raise APIError(404, "not_found")
        if previous is not None:
            return previous
        candidate.device_id, candidate.product = device.id, device.product
        assert settings is not None
        impact, precondition = deployment_changes.snapshot(db, action, normalized, settings, now)
        normalized["_snapshot"] = impact
        candidate.payload_json = normalized
    elif action.startswith("release."):
        if action == "release.import":
            product = normalized["metadata"]["product"]
        else:
            product = release_changes.release_row(db, normalized["release_id"]).product
        if principal.products is not None and product not in principal.products:
            raise APIError(404, "not_found")
        if previous is None:
            candidate.product = product
        if not can_access(candidate, principal):
            raise APIError(403, "forbidden")
        if previous is not None:
            return previous
        impact, precondition = release_changes.snapshot(db, action, normalized)
        normalized["_snapshot"] = impact
        candidate.payload_json = normalized
    elif action == "device.revoke_token":
        device = _device(db, normalized["device_id"])
        # Enforce today's row restrictions even for a replay of an old proposal.
        if (principal.device_ids is not None and device.id not in principal.device_ids) or (
            principal.products is not None and device.product not in principal.products
        ):
            raise APIError(404, "not_found")
        normalized["_snapshot"] = {
            "name": device.name,
            "product": device.product,
            "deployment_id": _assignment(db, device),
        }
        if previous is None:
            candidate.payload_json = normalized
            candidate.product = device.product
        precondition = _precondition(db, device)
    else:
        precondition = _hash(normalized)
    if not can_access(candidate, principal):
        raise APIError(403, "forbidden")
    if previous is not None:
        return previous
    expires_at = now + timedelta(minutes=10)
    if principal.expires_at is not None:
        expires_at = min(expires_at, principal.expires_at)
    if expires_at <= now:
        raise APIError(403, "forbidden")
    pending = db.scalar(
        select(func.count())
        .select_from(MCPChange)
        .where(
            MCPChange.client_key == principal.client_id,
            MCPChange.status == "pending",
            MCPChange.expires_at > now,
        )
    )
    if pending is not None and pending >= 50:
        raise APIError(429, "too_many_pending_changes")
    candidate.id = str(uuid4())
    candidate.subject = principal.subject
    candidate.request_id = request_id
    candidate.request_hash = digest
    candidate.precondition_hash = precondition
    candidate.required_scopes = sorted(SCOPES[action])
    candidate.reason = reason
    candidate.status = "pending"
    candidate.created_at = now
    candidate.expires_at = expires_at
    candidate.trace_id = trace_id
    db.add(candidate)
    _audit(db, candidate, "mcp:" + candidate.principal_key, "mcp.propose", now, reason)
    db.flush()
    return candidate


def get_owned(db: Session, principal: Principal, change_id: str, now: datetime) -> MCPChange:
    change = db.get(MCPChange, change_id, populate_existing=True)
    if change is None or not can_access(change, principal):
        raise APIError(404, "not_found")
    if change.action in {"release.set_notes", "release.withdraw"} and change.payload_json:
        release = release_changes.release_row(db, change.payload_json["release_id"])
        if principal.products is not None and release.product not in principal.products:
            raise APIError(404, "not_found")
    if change.action.startswith("deployment.") and change.payload_json:
        _, release, _ = deployment_changes.rows(db, change.action, change.payload_json)
        if principal.products is not None and release.product not in principal.products:
            raise APIError(404, "not_found")
    if change.action == "device.revoke_token" or change.action.startswith("deployment."):
        device = db.get(Device, change.device_id)
        if device is not None and (
            (principal.products is not None and device.product not in principal.products)
            or (principal.device_ids is not None and device.id not in principal.device_ids)
        ):
            raise APIError(404, "not_found")
    return change


def decide(
    db: Session,
    change_id: str,
    actor: Actor,
    approve: bool,
    reason: str | None,
    now: datetime,
    authorized: Callable[[MCPChange], bool],
    prepared: PreparedRelease | None = None,
    preparation_error: str | None = None,
    settings: Settings | None = None,
) -> MCPChange:
    """Return terminal failures for the caller to commit before reporting an error."""
    change = db.get(MCPChange, change_id, populate_existing=True)
    if change is None:
        raise APIError(404, "not_found")
    if change.status != "pending":
        return change
    decision_reason = _reason(reason) if not approve else None
    status, error = "applied", None
    device = None
    if change.expires_at <= now:
        status, error = "expired", "change_expired"
    elif not authorized(change):
        status, error = "stale", "stale_change"
    elif not approve:
        status = "rejected"
    elif change.action.startswith("deployment."):
        assert settings is not None
        try:
            payload = {
                key: value
                for key, value in (change.payload_json or {}).items()
                if key != "_snapshot"
            }
            payload = _normalize(change.action, payload)
            _, precondition = deployment_changes.snapshot(db, change.action, payload, settings, now)
            if precondition != change.precondition_hash:
                status, error = "stale", "stale_change"
        except APIError as exc:
            status = "stale"
            error = exc.code if exc.code == "active_deployment_exists" else "stale_change"
    elif change.action.startswith("release."):
        payload = {
            key: value for key, value in (change.payload_json or {}).items() if key != "_snapshot"
        }
        try:
            payload = _normalize(change.action, payload)
            _, precondition = release_changes.snapshot(db, change.action, payload)
            if precondition != change.precondition_hash:
                status, error = "stale", "stale_change"
            elif change.action == "release.import":
                if preparation_error:
                    status, error = "failed", preparation_error
                elif prepared is None or not release_changes.preparation_matches(payload, prepared):
                    status, error = "failed", "artifact_mismatch"
        except APIError as exc:
            status, error = (
                ("failed", "release_exists")
                if exc.code == "release_exists"
                else ("stale", "stale_change")
            )
    elif change.action == "device.revoke_token":
        device = db.get(Device, change.device_id, populate_existing=True)
        if device is None or _precondition(db, device) != change.precondition_hash:
            status, error = "stale", "stale_change"
    elif change.action == "device.create" and (
        change.payload_json is None or _hash(change.payload_json) != change.precondition_hash
    ):
        status, error = "stale", "stale_change"
    elif change.action != "device.create":
        status, error = "failed", "unsupported_action"
    # The caller holds BEGIN IMMEDIATE. The condition also protects accidental reuse.
    result = db.execute(
        update(MCPChange)
        .where(
            MCPChange.id == change.id,
            MCPChange.status == "pending",
        )
        .values(status=status, error_code=error, decided_at=now, decided_by=actor.name)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        db.refresh(change)
        return change
    if status == "applied":
        if change.action.startswith("deployment."):
            assert settings is not None
            _apply_deployment(db, change, actor, now, settings)
        elif change.action.startswith("release."):
            _apply_release(db, change, actor, now, prepared)
        elif change.action == "device.create":
            body = DeviceCreate.model_validate(change.payload_json)
            device = Device(id=str(uuid4()), token_digest=None, created_at=now, **body.model_dump())
            db.add(device)
        elif change.action == "device.revoke_token":
            assert device is not None
            device.token_digest = None
        if not change.action.startswith(("release.", "deployment.")):
            assert device is not None
            change.result_json = {"id": device.id, "credentials_active": False}
            _audit(
                db,
                change,
                actor.name,
                change.action,
                now,
                change.reason,
                result=change.result_json,
                approver=actor.name,
                device_id=device.id,
            )
    _audit(
        db,
        change,
        actor.name,
        "mcp." + status,
        now,
        decision_reason,
        error_code=error,
        approver=actor.name,
    )
    db.flush()
    return change


def _audit_context(change: MCPChange, actor: Actor) -> dict:
    return {
        "change_id": change.id,
        "principal_key": change.principal_key,
        "subject": change.subject,
        "client_id": change.client_key,
        "request_id": change.request_id,
        "trace_id": change.trace_id,
        "approver": actor.name,
        "action": change.action,
    }


def _apply_release(
    db: Session, change: MCPChange, actor: Actor, now: datetime, prepared: PreparedRelease | None
) -> None:
    assert change.payload_json is not None
    payload = change.payload_json
    linkage = _audit_context(change, actor)
    if change.action == "release.import":
        assert prepared is not None
        change.result_json = upload.register_release(
            db, prepared, actor=actor, now=now, audit_context=linkage
        )
    elif change.action == "release.set_notes":
        notes_changed = (
            release_changes.release_row(db, payload["release_id"]).notes != payload["notes"]
        )
        catalog.patch_release(
            db,
            _UUID4.validate_python(payload["release_id"]),
            notes=payload["notes"],
            actor=actor,
            now=now,
            audit_context=linkage,
        )
        change.result_json = {"id": payload["release_id"], "notes_changed": notes_changed}
    else:
        catalog.withdraw_release(
            db,
            _UUID4.validate_python(payload["release_id"]),
            reason=change.reason or "",
            actor=actor,
            now=now,
            audit_context=linkage,
        )
        change.result_json = {"id": payload["release_id"], "state": "withdrawn"}


def _apply_deployment(
    db: Session, change: MCPChange, actor: Actor, now: datetime, settings: Settings
) -> None:
    assert change.payload_json is not None
    payload = change.payload_json
    linkage = _audit_context(change, actor)
    if change.action == "deployment.create":
        result = deployments.create_deployment(
            db,
            actor,
            _UUID4.validate_python(payload["device_id"]),
            _UUID4.validate_python(payload["release_id"]),
            settings.firmware_dir,
            now,
            audit_context=linkage,
        )
    elif change.action == "deployment.cancel":
        result = deployments.cancel_deployment(
            db, actor, payload["deployment_id"], change.reason or "", now, audit_context=linkage
        )
    else:
        result = deployments.retry_deployment(
            db,
            actor,
            payload["deployment_id"],
            change.reason or "",
            settings,
            now,
            audit_context=linkage,
        )
    change.result_json = result.model_dump(mode="json", exclude={"reason"})
