"""Read-only deployment check, usable before switching traffic or migrating SQLite."""

import asyncio
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
import jwt

from app.config import Settings
from app.errors import APIError
from app.firmware.inbox import available
from app.mcp_server.auth import Auth
from app.mcp_server.context import PROPOSE_SCOPES


async def check(settings: Settings) -> None:
    if settings.mcp_mode == "off":
        raise ValueError("Select read or propose for preflight")
    if (
        urlsplit(settings.mcp_resource_url or "").hostname
        == urlsplit(settings.public_base_url).hostname
    ):
        raise ValueError("Use separate OTA and MCP hosts")
    auth = Auth(settings)
    try:
        if not auth.policy.clients:
            raise ValueError("No MCP clients configured")
        if any(set(client.scopes) - PROPOSE_SCOPES for client in auth.policy.clients.values()):
            raise ValueError("Unknown scope in MCP policy")
        if not any(
            auth.scopes.intersection(client.scopes)
            and (client.bearer_expires_at is None or client.bearer_expires_at > datetime.now(UTC))
            for client in auth.policy.clients.values()
        ):
            raise ValueError("Policy grants no scopes in this mode")
        if settings.mcp_inbox_dir is not None and not available(settings):
            raise ValueError("Inbox is not a trusted read-only mount")
        if settings.mcp_auth_mode == "oauth":
            await auth.verification_keys()
    finally:
        await auth.aclose()


def run() -> None:
    try:
        settings = Settings()
        asyncio.run(check(settings))
    except (
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        OverflowError,
        OSError,
        TimeoutError,
        jwt.PyJWTError,
        httpx.HTTPError,
        APIError,
    ):
        raise SystemExit(
            "MCP preflight failed. Check mode, separate hosts, policy, inbox and HTTPS JWKS."
        ) from None
    print(
        f"MCP preflight OK ({settings.mcp_mode}, {settings.mcp_auth_mode}). Verify public and private routes separately."
    )
