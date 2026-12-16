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
    "ota_deployment_get": {"ota:deployments:read"},
}
READ_SCOPES = frozenset().union(*TOOL_SCOPES.values())


CHANGE_SCOPES = {
    "ota_device_create": {"ota:devices:read", "ota:devices:create"},
    "ota_device_revoke_token": {"ota:devices:read", "ota:devices:revoke"},
    "ota_change_get": {"ota:devices:read"},
}
TOOL_SCOPES.update(CHANGE_SCOPES)
PROPOSE_SCOPES = frozenset().union(*TOOL_SCOPES.values())


def allowed(name: str, principal: Principal, mode: str = "read") -> bool:
    if mode == "off" or (name in CHANGE_SCOPES and mode != "propose"):
        return False
    if name == "ota_change_get" and not principal.scopes.intersection(PROPOSE_SCOPES - READ_SCOPES):
        return False
    if name == "ota_overview" and (
        principal.device_ids is not None or principal.products is not None
    ):
        return False
    return name in TOOL_SCOPES and TOOL_SCOPES[name] <= principal.scopes
