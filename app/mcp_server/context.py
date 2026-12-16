"""Immutable request identity and the complete read-mode allowlist."""

from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    client_id: str
    scopes: frozenset[str]
    products: frozenset[str] | None
    device_ids: frozenset[str] | None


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


def allowed(name: str, principal: Principal) -> bool:
    if name == "ota_overview" and (
        principal.device_ids is not None or principal.products is not None
    ):
        return False
    return name in TOOL_SCOPES and TOOL_SCOPES[name] <= principal.scopes
