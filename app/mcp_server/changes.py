"""MCP proposals and status. Only the authenticated web UI may decide."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import UUID4, AwareDatetime, BaseModel, StringConstraints

from app.db.models import MCPChange
from app.errors import APIError
from app.firmware import inbox
from app.mcp_server.context import Principal, allowed
from app.mcp_server.schemas import DeploymentCheckOutput, DeploymentSummary, Model
from app.schemas import Compatibility, DeploymentCreate, DeviceCreate, Hash, Positive
from app.services import changes, write_transaction
from app.services.deployment_changes import CancelPayload, RetryPayload
from app.services.release_changes import ImportPayload, NotesPayload, WithdrawPayload


class Proposal(Model):
    request_id: UUID4
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class CreateDevice(Proposal, DeviceCreate):
    pass


class RevokeDevice(Proposal):
    device_id: UUID4


class ImportRelease(Proposal, ImportPayload):
    pass


class WithdrawRelease(Proposal, WithdrawPayload):
    pass


class EditNotes(Proposal, NotesPayload):
    pass


class CreateAssignment(Proposal, DeploymentCreate):
    pass


class CancelAssignment(Proposal, CancelPayload):
    pass


class RetryAssignment(Proposal, RetryPayload):
    pass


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


class ReleaseImpact(Compatibility):
    build: int
    version: str
    artifact_id: UUID4 | None = None
    release_id: UUID4 | None = None
    sha256: Hash
    size: Positive
    state: str | None = None
    active_deployment_ids: list[UUID4] | None = None
    active_deployment_count: int | None = None


class Imported(Model):
    id: UUID4
    sha256: Hash
    size: Positive


class Edited(Model):
    id: UUID4
    notes_changed: bool


class Withdrawn(Model):
    id: UUID4
    state: Literal["withdrawn"]


class AssignmentImpact(DeploymentCheckOutput):
    device_count: Literal[1]


class ControlImpact(Model):
    deployment_id: UUID4
    device_id: UUID4
    release_id: UUID4
    control_state: str
    result_state: str
    retry_generation: int
    current_build: int | None = None
    current_sha256: Hash | None = None
    target_build: int | None = None
    target_sha256: Hash | None = None
    warning: str | None = None
    expected_generation: int | None = None
    retry_block: str | None = None
    next_retry_at: AwareDatetime | None = None


Impact = DeviceImpact | ReleaseImpact | AssignmentImpact | ControlImpact


class ChangeOutput(Model):
    change_id: UUID4
    action: Literal[
        "device.create",
        "device.revoke_token",
        "release.import",
        "release.set_notes",
        "release.withdraw",
        "deployment.create",
        "deployment.cancel",
        "deployment.retry",
    ]
    status: Literal["pending", "applied", "expired", "rejected", "stale", "failed"]
    expires_at: AwareDatetime
    review_url: str
    impact: Impact | None
    result: DeviceResult | Imported | Edited | Withdrawn | DeploymentSummary | None
    error_code: str | None


ACTIONS = {
    "ota_deployment_create": "deployment.create",
    "ota_deployment_cancel": "deployment.cancel",
    "ota_deployment_retry": "deployment.retry",
    "ota_release_import": "release.import",
    "ota_release_set_notes": "release.set_notes",
    "ota_release_withdraw": "release.withdraw",
    "ota_device_create": "device.create",
    "ota_device_revoke_token": "device.revoke_token",
}
TOOLS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "ota_deployment_create": (CreateAssignment, ChangeOutput),
    "ota_deployment_cancel": (CancelAssignment, ChangeOutput),
    "ota_deployment_retry": (RetryAssignment, ChangeOutput),
    "ota_device_create": (CreateDevice, ChangeOutput),
    "ota_device_revoke_token": (RevokeDevice, ChangeOutput),
    "ota_change_get": (GetChange, ChangeOutput),
    "ota_release_import": (ImportRelease, ChangeOutput),
    "ota_release_set_notes": (EditNotes, ChangeOutput),
    "ota_release_withdraw": (WithdrawRelease, ChangeOutput),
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


def _response(change: MCPChange, now: datetime, base: str, principal: Principal) -> dict:
    # Explicit projection: no digest, reason, raw payload or administrative notes.
    impact: Impact | None = None
    if change.payload_json and change.action.startswith("deployment."):
        snapshot = change.payload_json["_snapshot"]
        if change.action == "deployment.create":
            impact = AssignmentImpact.model_validate(snapshot)
        else:
            fields = set(ControlImpact.model_fields)
            if "ota:devices:read" not in principal.scopes:
                fields -= {"current_build", "current_sha256"}
            if "ota:releases:read" not in principal.scopes:
                fields -= {"target_build", "target_sha256"}
            impact = ControlImpact.model_validate(
                {k: v for k, v in snapshot.items() if k in fields}
            )
    elif change.payload_json and change.action.startswith("release."):
        preview = dict(change.payload_json["_snapshot"])
        if "active_deployment_ids" in preview:
            # The web detail shows the full set. Bound both copies of the MCP reply.
            preview["active_deployment_ids"] = preview["active_deployment_ids"][:50]
        impact = ReleaseImpact.model_validate(preview)
    elif change.payload_json:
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
    if name == "ota_release_import":
        if not inbox.available(state.settings):
            raise APIError(503, "unavailable")
        if arguments["expected_size"] > state.settings.max_firmware_bytes:
            raise APIError(422, "firmware_too_large")
    base = state.settings.public_base_url
    if name == "ota_change_get":
        with state.database.session() as db:
            now = state.clock()
            change = changes.get_owned(db, principal, arguments["change_id"], now)
            return _response(change, now, base, principal)
    with write_transaction(state.database) as db:
        now = state.clock()
        if principal.expires_at is None and state.settings.mcp_auth_mode != "bearer":
            raise APIError(403, "change_expired")
        if principal.expires_at is not None and principal.expires_at <= now:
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
            settings=state.settings,
        )
        return _response(change, now, base, principal)
