"""Exercise SDK JSON-RPC over its real ASGI transport, with per-call identity."""

import json
from typing import Any

import anyio
import httpx
import pytest
from pydantic import BaseModel, ConfigDict
from starlette.types import Receive, Scope, Send

from app.errors import APIError
from app.mcp_server import reads
from app.mcp_server.context import Principal, principal_var, trace_var
from app.mcp_server.transport import build_transport


class ProbeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    count: int = 1


class ProbeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str
    count: int


@pytest.mark.parametrize("revision", ["2025-06-18", "2026-07-28"])
def test_transport_contract_and_principal_isolation(monkeypatch, revision):
    monkeypatch.setattr(reads, "TOOLS", {"ota_devices_list": (ProbeInput, ProbeOutput)})

    def execute(name, arguments, principal, state):
        assert name == "ota_devices_list"
        return {"subject": principal.subject, "count": arguments["count"]}

    monkeypatch.setattr(reads, "execute", execute)

    async def check():
        app, lifespan = build_transport(object())

        async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
            headers = dict(scope["headers"])
            subject = headers.get(b"x-subject", b"alice").decode()
            scopes = frozenset() if subject == "denied" else frozenset({"ota:devices:read"})
            principal = Principal(subject, "test", scopes, None, None)
            token = principal_var.set(principal)
            trace_token = trace_var.set(f"trace-{subject}")
            try:
                await app(scope, receive, send)
            finally:
                principal_var.reset(token)
                trace_var.reset(trace_token)

        async with (
            lifespan,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=authenticated), base_url="http://ota.test"
            ) as client,
        ):

            async def rpc(method, params=None, subject="alice"):
                body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
                if revision == "2026-07-28":
                    params = {
                        **(params or {}),
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": revision,
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    }
                if params is not None:
                    body["params"] = params
                response = await client.post(
                    "/mcp",
                    json=body,
                    headers={
                        "accept": "application/json, text/event-stream",
                        "mcp-protocol-version": revision,
                        "x-subject": subject,
                        "mcp-method": method,
                        "mcp-name": (params or {}).get("name", "")
                        if isinstance((params or {}).get("name", ""), str)
                        else "",
                    },
                )
                assert response.headers["content-type"].startswith("application/json")
                assert "mcp-session-id" not in response.headers
                return response

            if revision == "2025-06-18":
                initialized = await rpc(
                    "initialize",
                    {
                        "protocolVersion": revision,
                        "capabilities": {},
                        "clientInfo": {"name": "probe", "version": "1"},
                    },
                )
                assert initialized.json()["result"]["protocolVersion"] == revision
            else:
                assert "result" in (await rpc("server/discover")).json()
            catalog = (await rpc("tools/list")).json()["result"]["tools"]
            assert [tool["name"] for tool in catalog] == ["ota_devices_list"]
            assert catalog[0]["inputSchema"]["additionalProperties"] is False
            assert catalog[0]["outputSchema"]["additionalProperties"] is False
            assert catalog[0]["annotations"]["readOnlyHint"] is True
            assert (await rpc("tools/list", subject="denied")).json()["result"]["tools"] == []

            async def call(subject):
                result = (
                    await rpc(
                        "tools/call",
                        {
                            "name": "ota_devices_list",
                            "arguments": {"count": 2},
                        },
                        subject,
                    )
                ).json()["result"]
                assert result["isError"] is False
                assert result["structuredContent"] == {"subject": subject, "count": 2}
                assert json.loads(result["content"][0]["text"]) == result["structuredContent"]

            async with anyio.create_task_group() as group:
                for subject in ["alice", "bob", "alice", "bob"]:
                    group.start_soon(call, subject)
            for arguments in [{"count": "2"}, {"secret": "do not reflect me"}]:
                response = await rpc(
                    "tools/call",
                    {
                        "name": "ota_devices_list",
                        "arguments": arguments,
                    },
                )
                error = response.json()["result"]
                assert error["isError"] is True
                assert error["structuredContent"]["code"] == "validation_error"
                assert "do not reflect me" not in response.text
            denied = (
                await rpc(
                    "tools/call",
                    {
                        "name": "ota_devices_list",
                        "arguments": {},
                    },
                    "denied",
                )
            ).json()["result"]
            assert denied["structuredContent"] == {
                "code": "insufficient_scope",
                "trace_id": "trace-denied",
                "retryable": False,
            }
            unknown = (await rpc("tools/call", {"name": "ota_device_create"})).json()
            assert unknown["result"]["isError"] is True
            for invalid_params in [
                {"name": "ota_devices_list", "arguments": "SECRET-ARGUMENT"},
                {"name": {"SECRET-NAME": True}},
            ]:
                invalid = await rpc("tools/call", invalid_params)
                assert "error" in invalid.json()
                assert "SECRET" not in invalid.text
            for method in ["resources/list", "prompts/list", "logging/setLevel", "SECRET-METHOD"]:
                response = await rpc(method)
                assert "error" in response.json()
                assert "SECRET" not in response.text

    anyio.run(check)


def test_transport_sanitizes_errors_and_output(monkeypatch, caplog):
    monkeypatch.setattr(reads, "TOOLS", {"ota_devices_list": (ProbeInput, ProbeOutput)})
    cases = [APIError(404, "not_found", "SECRET"), RuntimeError("SECRET"), {"secret": "SECRET"}]

    async def check():
        app, lifespan = build_transport(object())
        principal = Principal("alice", "test", frozenset({"ota:devices:read"}), None, None)
        async with (
            lifespan,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://ota.test"
            ) as client,
        ):
            token = principal_var.set(principal)
            trace_token = trace_var.set("safe-trace")
            try:
                for case, expected in zip(cases, ["not_found", "internal_error", "internal_error"]):

                    def execute(*args, case=case):
                        if isinstance(case, Exception):
                            raise case
                        return case

                    monkeypatch.setattr(reads, "execute", execute)
                    response = await client.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "ota_devices_list", "arguments": {}},
                        },
                        headers={
                            "accept": "application/json, text/event-stream",
                            "mcp-protocol-version": "2025-06-18",
                        },
                    )
                    assert "SECRET" not in response.text
                    assert response.json()["result"]["structuredContent"]["code"] == expected
            finally:
                principal_var.reset(token)
                trace_var.reset(trace_token)
        assert "SECRET" not in caplog.text

    anyio.run(check)


def test_official_sdk_client_over_asgi(monkeypatch):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    monkeypatch.setattr(reads, "TOOLS", {"ota_devices_list": (ProbeInput, ProbeOutput)})
    monkeypatch.setattr(
        reads,
        "execute",
        lambda name, args, principal, state: {
            "subject": principal.subject,
            "count": args["count"],
        },
    )

    async def check():
        app, lifespan = build_transport(object())

        async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
            # Scope identity must prevail over any missing or stale contextvars.
            scope["state"] = {
                "mcp_principal": Principal(
                    "sdk-user", "sdk", frozenset({"ota:devices:read"}), None, None
                ),
                "trace_id": "sdk-trace",
            }
            await app(scope, receive, send)

        async with (
            lifespan,
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=authenticated)) as http_client,
            Client(
                streamable_http_client("http://ota.test/mcp", http_client=http_client)
            ) as client,
        ):
            assert client.protocol_version == "2026-07-28"
            tools = await client.list_tools()
            assert [tool.name for tool in tools.tools] == ["ota_devices_list"]
            result = await client.call_tool("ota_devices_list", {"count": 3})
            assert result.structured_content == {"subject": "sdk-user", "count": 3}
            assert result.is_error is False

    anyio.run(check)


@pytest.mark.parametrize("mode", ["read", "propose"])
@pytest.mark.parametrize(
    "missing_scope",
    [None, "ota:devices:read", "ota:releases:read", "ota:deployments:read"],
)
def test_deployment_check_sdk_scopes_and_schema(station, mode, missing_scope):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    from app.db.models import Device

    original, database, _, device_id, release_id = station
    with database.session() as db, db.begin():
        db.get(Device, device_id).ota_slot_size = 1024
    state = original.app.state
    state.settings = state.settings.model_copy(update={"mcp_mode": mode})
    scopes = {"ota:devices:read", "ota:releases:read", "ota:deployments:read"}
    if missing_scope:
        scopes.remove(missing_scope)
    principal = Principal("sdk-user", "sdk", frozenset(scopes), None, None)

    async def check():
        app, lifespan = build_transport(state)

        async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
            scope["state"] = {"mcp_principal": principal, "trace_id": "check-trace"}
            await app(scope, receive, send)

        async with (
            lifespan,
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=authenticated)) as http,
            Client(streamable_http_client("http://ota.test/mcp", http_client=http)) as sdk,
        ):
            tools = {tool.name: tool for tool in (await sdk.list_tools()).tools}
            assert ("ota_deployment_check" in tools) is (missing_scope is None)
            if missing_scope is None:
                tool = tools["ota_deployment_check"]
                assert tool.input_schema["additionalProperties"] is False
                assert tool.output_schema["additionalProperties"] is False
                assert set(tool.input_schema["required"]) == {"device_id", "release_id"}
                assert tool.annotations.read_only_hint is True
                assert tool.annotations.idempotent_hint is True
            result = await sdk.call_tool(
                "ota_deployment_check", {"device_id": device_id, "release_id": release_id}
            )
            assert result.is_error is (missing_scope is not None)
            if missing_scope:
                assert result.structured_content["code"] == "insufficient_scope"
            else:
                assert result.structured_content["allowed"] is True
                assert result.structured_content["web_reason"] is None
                assert result.structured_content["ota_slot_size"] == 1024
                assert result.structured_content == json.loads(result.content[0].text)

    anyio.run(check)
