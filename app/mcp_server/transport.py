"""Official SDK transport for the mode-specific MCP catalog."""

import json
import logging
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import uuid4

import anyio
from mcp import types
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.errors import MCP_REQUEST_LIMIT, APIError
from app.firmware import inbox
from app.mcp_server import changes, reads
from app.mcp_server.context import Principal, allowed, principal_var, trace_var

_DESCRIPTIONS = {
    "ota_release_import": "Propose registering one trusted inbox build by UUID, SHA-256, byte size and metadata. No deployment. Requires web approval.",
    "ota_release_set_notes": "Propose replacing only the notes of a visible firmware release. Web approval required.",
    "ota_release_withdraw": "Propose stopping distribution without deleting the image or rolling back devices. Preview includes total and up to 50 active assignment IDs. Requires web approval.",
    "ota_device_create": "Propose a new inactive device. Requires separate administrator approval. Reuse request_id only for an identical retry. No token is issued.",
    "ota_device_revoke_token": "Propose revoking one station credential. A web administrator must approve before access is lost. Reuse request_id on retry.",
    "ota_change_get": "Read the status of your own proposal by change_id. Pending means no change has been applied.",
    "ota_overview": "Read global counts of offline devices and unknown, failed, rolled-back or unavailable outcomes. Requires unrestricted visibility.",
    "ota_devices_list": "List visible devices with product and contact-state filters, recent contact, active credentials and firmware build; uses bounded cursor pages.",
    "ota_device_get": "Read one visible device, distinguishing currently observed firmware from last confirmed firmware. Downloading an image does not confirm installation.",
    "ota_device_history": "Read a visible device's bounded timeline filtered by kind, time, release or deployment. Raw diagnostics and network identifiers are excluded.",
    "ota_releases_list": "List visible releases filtered by product, hardware revision and state, with build, size and file availability; uses bounded cursor pages.",
    "ota_release_get": "Read release compatibility, version, build, SHA-256, size, notes, file availability and separately recorded integrity status. Does not hash firmware during the call.",
    "ota_deployments_list": "List visible deployment assignments and their control and result states with device, release and state filters; uses bounded cursor pages.",
    "ota_deployment_check": "Check one device and release without making changes. MCP additionally requires active credentials and a known OTA slot size. A successful check does not reserve the device.",
    "ota_deployment_create": "Propose one assignment for web approval. Applied means assigned, not installed. Follow ota_deployment_get and ota_device_history for confirmation.",
    "ota_deployment_cancel": "Propose stopping future offers. Cancellation cannot stop firmware already downloaded. Requires web approval.",
    "ota_deployment_retry": "Only on an explicit operator request, propose one new retry generation using the last observed generation. Requires web approval. Never retry automatically.",
    "ota_deployment_get": "Observe one visible deployment's control state, result, retry generation and restrictions, confirmation and timeout_due at observed_at. Does not expire attempts or prove installation from a download.",
}
_SAFE_CODES = frozenset(
    {
        "not_found",
        "release_exists",
        "active_deployment_exists",
        "incompatible",
        "already_running",
        "attempt_active",
        "retry_not_required",
        "deployment_inactive",
        "deployment_completed",
        "stale_change",
        "credentials_inactive",
        "ota_slot_size_unknown",
        "release_unavailable",
        "firmware_too_large",
        "invalid_cursor",
        "validation_error",
        "unavailable",
        "response_too_large",
        "idempotency_conflict",
        "insufficient_scope",
        "change_expired",
        "too_many_pending_changes",
        "forbidden",
        "reason_required",
    }
)


def _identity(ctx: ServerRequestContext[Any]) -> tuple[Principal, str]:
    if isinstance(ctx.request, Request):
        state = ctx.request.scope.get("state", {})
        principal = state.get("mcp_principal")
        if isinstance(principal, Principal):
            return principal, state.get("trace_id") or str(uuid4())
    # The stateless legacy SDK creates a fresh task from the ASGI request.
    # These variables are only a fallback; HTTP scope state is authoritative.
    return principal_var.get(), trace_var.get()


def _result(data: dict[str, Any], *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        structured_content=data,
        is_error=error,
    )


def _error(code: str, trace: str, *, retryable: bool = False) -> types.CallToolResult:
    return _result({"code": code, "trace_id": trace, "retryable": retryable}, error=True)


def build_transport(state: Any) -> tuple[ASGIApp, AbstractAsyncContextManager[None]]:
    """Build once per application and enter the returned lifespan before use.

    Authentication, Host/Origin checks and budgets belong to the outer ASGI
    boundary. The SDK owns protocol negotiation, discovery and JSON-RPC.
    """
    # SDK parse/validation logs may contain submitted values. Stop that whole
    # namespace at its root, including loggers initialized after this function.
    sdk_logger = logging.getLogger("mcp")
    sdk_logger.handlers = [logging.NullHandler()]
    sdk_logger.propagate = False
    for name in tuple(logging.Logger.manager.loggerDict):
        if name.startswith("mcp."):
            child = logging.getLogger(name)
            child.handlers.clear()
            child.propagate = True

    mode = getattr(getattr(state, "settings", None), "mcp_mode", "read")
    registry = dict(reads.TOOLS)
    if mode == "propose":
        registry.update(changes.TOOLS)

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        principal, _ = _identity(ctx)
        tools = []
        for name, (input_model, output_model) in registry.items():
            if not allowed(name, principal, mode):
                continue
            if name == "ota_release_import" and not await anyio.to_thread.run_sync(
                inbox.available, state.settings
            ):
                continue
            tools.append(
                types.Tool(
                    name=name,
                    description=_DESCRIPTIONS[name],
                    input_schema=input_model.model_json_schema(),
                    output_schema=output_model.model_json_schema(),
                    annotations=types.ToolAnnotations(
                        read_only_hint=name not in changes.ACTIONS,
                        destructive_hint=name
                        in {
                            "ota_device_revoke_token",
                            "ota_release_withdraw",
                            "ota_deployment_cancel",
                            "ota_deployment_retry",
                            "ota_deployment_create",
                        },
                        idempotent_hint=True,
                        open_world_hint=False,
                    ),
                )
            )
        return types.ListToolsResult(tools=tools)

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        principal, trace = _identity(ctx)
        if params.name not in registry:
            return _error("unknown_tool", trace)
        if not allowed(params.name, principal, mode):
            return _error("insufficient_scope", trace)
        input_model, output_model = registry[params.name]
        try:
            arguments = input_model.model_validate_json(
                json.dumps(params.arguments or {}), strict=True, extra="forbid"
            ).model_dump(mode="json")
        except (ValidationError, ValueError, TypeError):
            return _error("validation_error", trace)
        try:
            if params.name in changes.TOOLS:
                value = await anyio.to_thread.run_sync(
                    changes.execute, params.name, arguments, principal, state, trace
                )
            else:
                value = await anyio.to_thread.run_sync(
                    reads.execute, params.name, arguments, principal, state
                )
            safe = output_model.model_validate(value, extra="forbid").model_dump(mode="json")
            return _result(safe)
        except APIError as exc:
            code = exc.code if exc.code in _SAFE_CODES else "request_error"
            return _error(code, trace, retryable=exc.status_code in {429, 503})
        except Exception:  # noqa: BLE001 - prevent dependency details escaping the protocol
            return _error("internal_error", trace)

    server: Server[Any] = Server(
        "ota-update-server",
        version="0.1.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=lambda name: (
            registry[name][0].model_json_schema() if name in registry else None
        ),
    )
    # Do not export spans derived from untrusted tool parameters.
    server.middleware.clear()

    async def safe_protocol_errors(
        ctx: ServerRequestContext[Any], call_next: CallNext
    ) -> HandlerResult:
        try:
            return await call_next(ctx)
        except MCPError as exc:
            if exc.error.code == -32601:
                # SDK otherwise includes the arbitrary submitted method in data.
                raise MCPError(code=-32601, message="Method not found") from None
            raise

    server.middleware.append(safe_protocol_errors)
    manager = StreamableHTTPSessionManager(
        server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        max_request_body_size=MCP_REQUEST_LIMIT,
    )

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        # Preserve identity on the SDK Request across task boundaries. Never
        # carry an identity from a previous call in transport/session objects.
        request_state = scope.setdefault("state", {})
        if "mcp_principal" not in request_state:
            request_state["mcp_principal"] = principal_var.get()
        if "trace_id" not in request_state:
            request_state["trace_id"] = trace_var.get()
        await manager.handle_request(scope, receive, send)

    return app, manager.run()
