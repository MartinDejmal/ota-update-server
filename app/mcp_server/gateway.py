"""HTTP boundary for the optional, stateless MCP resource."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import BoundedSemaphore

from starlette.datastructures import Headers, State
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.errors import MCP_REQUEST_LIMIT, MCP_RESPONSE_LIMIT, APIError, error_response
from app.mcp_server.auth import Auth
from app.mcp_server.context import CHANGE_SCOPES, TOOL_SCOPES, allowed, principal_var, trace_var
from app.mcp_server.transport import build_transport
from app.traffic import MCP_PATHS, RateLimiter


@asynccontextmanager
async def gateway_lifespan(state: State) -> AsyncIterator[None]:
    auth = Auth(state.settings)
    try:
        state.mcp_auth = auth
        state.mcp_limiter = RateLimiter(state.settings)
        state.mcp_transport, lifespan = build_transport(state)
        async with lifespan:
            yield
    finally:
        await auth.aclose()


async def _body(receive: Receive) -> bytes | None:
    data = bytearray()
    async with asyncio.timeout(10):
        while True:
            part = await receive()
            if part["type"] == "http.disconnect":
                return None
            chunk = part.get("body", b"")
            if len(data) + len(chunk) > MCP_REQUEST_LIMIT:
                raise APIError(413, "request_too_large")
            data.extend(chunk)
            if not part.get("more_body", False):
                return bytes(data)


def _tool_name(body: bytes) -> str | None:
    # Only preflight known tool permissions. Protocol validation belongs to the SDK.
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if isinstance(data, dict) and data.get("method") == "tools/call":
        params = data.get("params")
        if isinstance(params, dict) and isinstance(params.get("name"), str):
            return params["name"]
    return None


async def _dispatch(app: ASGIApp, scope: Scope, receive: Receive, send: Send, body: bytes) -> None:
    """Bound the complete JSON reply before sending its headers."""
    delivered = False
    start: Message = {}
    output = bytearray()

    async def replay() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    async def collect(message: Message) -> None:
        if message["type"] == "http.response.start":
            start.update(message)
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if len(output) + len(chunk) > MCP_RESPONSE_LIMIT:
                raise APIError(500, "mcp_response_too_large")
            output.extend(chunk)

    await app(scope, replay, collect)
    if not start:
        raise APIError(500, "mcp_transport_error")
    await send(start)
    await send({"type": "http.response.body", "body": bytes(output)})


class MCPGateway:
    def __init__(self, app: ASGIApp):
        self.app = app
        self.slots = BoundedSemaphore(2)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in MCP_PATHS:
            await self.app(scope, receive, send)
            return
        state = scope["app"].state
        headers = Headers(scope=scope)
        auth: Auth = state.mcp_auth
        trace = scope["state"]["trace_id"]
        try:
            if (
                len(headers.getlist("host")) != 1
                or len(headers.getlist("origin")) > 1
                or not auth.check_origin(headers.get("host", ""), headers.get("origin"))
            ):
                raise APIError(403, "forbidden")
            if scope["path"] == MCP_PATHS[1]:
                if state.settings.mcp_auth_mode == "bearer":
                    raise APIError(404, "not_found")
                if scope["method"] != "GET":
                    raise APIError(405, "method_not_allowed", headers={"Allow": "GET"})
                await JSONResponse(auth.metadata())(scope, receive, send)
                return
            if len(headers.getlist("authorization")) > 1:
                raise APIError(401, "invalid_token", headers={"WWW-Authenticate": auth.challenge()})
            principal = await auth.authenticate(headers.get("authorization", ""))
            if scope["method"] != "POST":
                raise APIError(405, "method_not_allowed", headers={"Allow": "POST"})
            retry = state.mcp_limiter.retry_after(principal.subject, "mcp_subject")
            if retry is not None:
                raise APIError(429, "rate_limited", headers={"Retry-After": str(retry)})
            if not self.slots.acquire(blocking=False):
                raise APIError(429, "mcp_busy", headers={"Retry-After": "1"})
            try:
                body = await _body(receive)
                if body is None:
                    return
                name = _tool_name(body)
                if (
                    name is not None
                    and name in TOOL_SCOPES
                    and (name not in CHANGE_SCOPES or state.settings.mcp_mode == "propose")
                    and not allowed(name, principal, state.settings.mcp_mode)
                ):
                    needed = " ".join(sorted(TOOL_SCOPES[name]))
                    raise APIError(
                        403,
                        "insufficient_scope",
                        headers={"WWW-Authenticate": auth.challenge(needed)},
                    )
                if not principal.scopes:
                    raise APIError(
                        403, "insufficient_scope", headers={"WWW-Authenticate": auth.challenge("")}
                    )
                scope["state"]["mcp_principal"] = principal
                identity = principal_var.set(principal)
                correlation = trace_var.set(trace)
                try:
                    # Never forward credentials or cookies to the protocol implementation.
                    protocol_scope = dict(scope)
                    protocol_scope["headers"] = [
                        (key, value)
                        for key, value in scope["headers"]
                        if key.lower() not in {b"authorization", b"cookie", b"proxy-authorization"}
                    ]
                    await _dispatch(state.mcp_transport, protocol_scope, receive, send, body)
                finally:
                    trace_var.reset(correlation)
                    principal_var.reset(identity)
            finally:
                self.slots.release()
        except TimeoutError:
            await error_response(408, "request_timeout", trace)(scope, receive, send)
        except APIError as exc:
            response = error_response(exc.status_code, exc.code, trace)
            response.headers.update(exc.headers)
            await response(scope, receive, send)
