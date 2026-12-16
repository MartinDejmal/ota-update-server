"""Immutable request identity and the mode-specific allowlists."""

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    client_id: str
    scopes: frozenset[str]
    products: frozenset[str] | None
    device_ids: frozenset[str] | None
    issuer: str = ""
    expires_at: datetime | None = None


principal_var: ContextVar[Principal] = ContextVar("mcp_principal")
trace_var: ContextVar[str] = ContextVar("mcp_trace")

TOOL_SCOPES = {
    "ota_overview": {"ota:overview"},
    "ota_devices_list": {"ota:devices:read"},
    "ota_device_get": {"ota:devices:read"},
    "ota_device_history": {"ota:devices:read", "ota:history:read"},
    "ota_releases_list": {"ota:releases:read"},
    "ota_release_get": {"ota:releases:read"},
    "ota_deployments_list": {"ota:deployments:read"},
    "ota_deployment_check": {"ota:deployments:read", "ota:devices:read", "ota:releases:read"},
    "ota_deployment_get": {"ota:deployments:read"},
}
READ_SCOPES = frozenset().union(*TOOL_SCOPES.values())


CHANGE_SCOPES = {
    "ota_device_create": {"ota:devices:read", "ota:devices:create"},
    "ota_device_revoke_token": {"ota:devices:read", "ota:devices:revoke"},
    "ota_release_import": {"ota:releases:read", "ota:releases:import"},
    "ota_release_set_notes": {"ota:releases:read", "ota:releases:edit"},
    "ota_release_withdraw": {"ota:releases:read", "ota:releases:withdraw"},
    "ota_deployment_create": TOOL_SCOPES["ota_deployment_check"] | {"ota:deployments:create"},
    "ota_deployment_cancel": {"ota:deployments:read", "ota:deployments:cancel"},
    "ota_deployment_retry": {"ota:deployments:read", "ota:deployments:retry"},
    # Status requires a complete set of scopes for at least one proposal type.
    "ota_change_get": set(),
}
TOOL_SCOPES.update(CHANGE_SCOPES)
PROPOSE_SCOPES = frozenset().union(*TOOL_SCOPES.values())


def allowed(name: str, principal: Principal, mode: str = "read") -> bool:
    if mode == "off" or (name in CHANGE_SCOPES and mode != "propose"):
        return False
    if name == "ota_change_get":
        return any(
            allowed(tool, principal, mode) for tool in CHANGE_SCOPES if tool != "ota_change_get"
        )
    if name in {"ota_overview", "ota_release_withdraw"} and (
        principal.device_ids is not None or principal.products is not None
    ):
        return False
    return name in TOOL_SCOPES and TOOL_SCOPES[name] <= principal.scopes
