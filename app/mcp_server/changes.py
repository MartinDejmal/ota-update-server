"""MCP proposals and status. Only the authenticated web UI may decide."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import UUID4, AwareDatetime, BaseModel, StringConstraints

from app.db.models import MCPChange
from app.errors import APIError
from app.mcp_server.context import Principal, allowed
from app.mcp_server.schemas import Model
from app.schemas import DeviceCreate
from app.services import changes, write_transaction


class Proposal(Model):
    request_id: UUID4
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class CreateDevice(Proposal, DeviceCreate):
    pass


class RevokeDevice(Proposal):
    device_id: UUID4


class GetChange(Model):
    change_id: UUID4


class DeviceImpact(Model):
    product: str
    name: str
    device_id: UUID4 | None = None
    deployment_id: UUID4 | None = None
    credentials_active_after: Literal[False] = False


class DeviceResult(Model):
    id: UUID4
    credentials_active: Literal[False]


class ChangeOutput(Model):
    change_id: UUID4
    action: Literal["device.create", "device.revoke_token"]
    status: Literal["pending", "applied", "expired", "rejected", "stale", "failed"]
    expires_at: AwareDatetime
    review_url: str
    impact: DeviceImpact | None
    result: DeviceResult | None
    error_code: str | None


ACTIONS = {"ota_device_create": "device.create", "ota_device_revoke_token": "device.revoke_token"}
TOOLS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "ota_device_create": (CreateDevice, ChangeOutput),
    "ota_device_revoke_token": (RevokeDevice, ChangeOutput),
    "ota_change_get": (GetChange, ChangeOutput),
}


def authorized(change: MCPChange, state: Any) -> bool:
    """Recheck the original grants against local policy without storing a bearer."""
    if state.settings.mcp_mode != "propose":
        return False
    try:
        current = state.mcp_auth.policy_identity(
            change.subject, change.client_key, frozenset(change.required_scopes), refresh=True
        )
    except ValueError:
        return False
    return current is not None and changes.can_access(change, current)


def _response(change: MCPChange, now: datetime, base: str) -> dict:
    # Explicit projection: no digest, reason, raw payload or administrative notes.
    impact = None
    if change.payload_json:
        snapshot = change.payload_json.get("_snapshot", change.payload_json)
        impact = DeviceImpact(
            name=snapshot["name"],
            product=change.product,
            device_id=change.device_id,
            deployment_id=snapshot.get("deployment_id"),
        )
    status = changes.effective_status(change, now)
    return ChangeOutput.model_validate(
        {
            "change_id": change.id,
            "action": change.action,
            "status": status,
            "expires_at": change.expires_at,
            "review_url": f"{base}/admin/changes/{change.id}",
            "impact": impact,
            "result": change.result_json,
            "error_code": "change_expired" if status == "expired" else change.error_code,
        }
    ).model_dump(mode="json")


def execute(name: str, arguments: dict, principal: Principal, state: Any, trace: str) -> dict:
    if state.settings.mcp_mode != "propose" or not allowed(name, principal, "propose"):
        raise APIError(403, "insufficient_scope")
    base = state.settings.public_base_url
    if name == "ota_change_get":
        with state.database.session() as db:
            now = state.clock()
            change = changes.get_owned(db, principal, arguments["change_id"], now)
            return _response(change, now, base)
    with write_transaction(state.database) as db:
        now = state.clock()
        if principal.expires_at is None or principal.expires_at <= now:
            raise APIError(403, "change_expired")
        change = changes.propose(
            db,
            principal,
            ACTIONS[name],
            arguments["request_id"],
            arguments["reason"],
            {k: v for k, v in arguments.items() if k not in {"request_id", "reason"}},
            trace,
            now,
        )
        return _response(change, now, base)
