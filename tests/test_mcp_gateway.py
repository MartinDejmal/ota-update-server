"""Gateway contract on the real application, including an isolated TLS client pilot."""

import asyncio
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import httpx
import httpx2
import jwt
import mcp
import pytest
import trustme
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.client.streamable_http import streamable_http_client

from app.config import Settings
from app.db.models import Deployment
from app.main import create_app
from app.mcp_server import reads
from app.mcp_server.auth import Auth
from app.mcp_server.context import READ_SCOPES, Principal
from app.traffic import MCP_PATHS

BASE = "https://ota.test"
DISCOVERY = MCP_PATHS[1]
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
    "Authorization": "Bearer private-canary",
}


def config(directory, base=BASE, **options):
    policy = directory / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "clients": {
                    "pilot": {
                        "subjects": ["operator"],
                        "scopes": sorted(READ_SCOPES),
                        "products": "*",
                        "device_ids": "*",
                    }
                }
            }
        )
    )
    return Settings(
        public_base_url=base,
        data_dir=directory / "db",
        mcp_mode="read",
        mcp_resource_url=base + "/mcp",
        mcp_issuer=base,
        mcp_jwks_url=base + "/keys",
        mcp_policy_file=policy,
        **options,
    )


def rpc(method="tools/list", **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.fixture
def gateway(tmp_path, station, monkeypatch):
    client, database, *_ = station
    settings = config(tmp_path).model_copy(update={"data_dir": database.path.parent})

    async def verify(self, authorization):
        assert authorization == HEADERS["Authorization"]
        return Principal("operator", "pilot", frozenset({"ota:devices:read"}), None, None)

    monkeypatch.setattr(Auth, "authenticate", verify)
    with TestClient(create_app(settings), base_url=BASE) as target:
        yield target, client.headers["authorization"]


def check_in(client, token):
    response = client.post(
        "/api/v1/check-in",
        headers={"Authorization": token},
        json={
            "request_id": str(uuid4()),
            "firmware": {"build": 1, "sha256": "a" * 64},
            "ota_slot_size": 1024,
            "events": [],
        },
    )
    assert response.status_code == 200


def test_disabled_and_anonymous_budget(station, tmp_path):
    client, database, *_ = station
    assert client.get(DISCOVERY).status_code == 404
    assert client.post("/mcp", json=rpc()).status_code == 404
    check_in(client, client.headers["authorization"])
    settings = config(tmp_path, request_rate_limit=1).model_copy(
        update={"data_dir": database.path.parent}
    )
    with TestClient(create_app(settings), base_url=BASE) as enabled:
        denied = enabled.get("/mcp")
        assert denied.status_code == 401 and DISCOVERY in denied.headers["www-authenticate"]
        busy = enabled.get("/mcp")
        assert busy.status_code == 429 and int(busy.headers["retry-after"]) > 0
        check_in(enabled, client.headers["authorization"])
        assert enabled.get("/health/ready").status_code == 200


def test_visibility_headers_and_trace(gateway, caplog):
    client, _ = gateway
    assert client.get(DISCOVERY).json()["resource"] == BASE + "/mcp"
    assert client.get("/mcp/", follow_redirects=False).status_code == 404
    for extra in [{"Origin": "https://other.invalid"}, {"Host": "other.invalid"}]:
        assert client.post("/mcp", headers=HEADERS | extra, json=rpc()).status_code == 403
    response = client.post("/mcp", headers=HEADERS, json=rpc())
    assert response.status_code == 200
    assert {t["name"] for t in response.json()["result"]["tools"]} == {
        "ota_device_get",
        "ota_devices_list",
    }
    denied = client.post("/mcp", headers=HEADERS, json=rpc("tools/call", name="ota_releases_list"))
    assert denied.status_code == 403 and "insufficient_scope" in denied.headers["www-authenticate"]
    assert "ota:releases:read" in denied.headers["www-authenticate"]
    unknown = client.post(
        "/mcp", headers=HEADERS, json=rpc("tools/call", name="ota_device_create", arguments={})
    )
    assert unknown.json().get("error") or unknown.json()["result"]["isError"]
    missing = client.post(
        "/mcp",
        headers=HEADERS,
        json=rpc("tools/call", name="ota_device_get", arguments={"device_id": str(uuid4())}),
    )
    error = missing.json()["result"]
    assert error["isError"] and error["structuredContent"]["code"] == "not_found"
    assert error["structuredContent"]["trace_id"] == missing.headers["x-trace-id"]
    assert "private-canary" not in caplog.text


def test_limits_and_slot_release(gateway, monkeypatch):
    client, token = gateway
    chunks = iter([b" " * 65536, b"x"])
    assert (
        client.post(
            "/mcp", headers=HEADERS | {"Content-Type": "application/json"}, content=chunks
        ).status_code
        == 413
    )
    barrier = threading.Barrier(3, timeout=10)
    resume = threading.Event()
    real = reads.execute

    def wait(*args):
        barrier.wait()
        resume.wait(10)
        return real(*args)

    monkeypatch.setattr(reads, "execute", wait)

    def request():
        return client.post(
            "/mcp", headers=HEADERS, json=rpc("tools/call", name="ota_devices_list", arguments={})
        )

    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(request) for _ in range(2)]
        try:
            barrier.wait()
            busy = request()
            assert busy.status_code == 429 and busy.headers["retry-after"] == "1"
            check_in(client, token)
        finally:
            resume.set()
        for call in calls:
            assert len(call.result().json()["result"]["structuredContent"]["items"]) == 1
    assert client.post("/mcp", headers=HEADERS, json=rpc()).status_code == 200


def test_output_limit_and_recovery(gateway, monkeypatch):
    client, _ = gateway

    with monkeypatch.context() as patch:
        patch.setattr("app.mcp_server.gateway.MCP_RESPONSE_LIMIT", 24)
        reply = client.post("/mcp", headers=HEADERS, json=rpc())
        assert reply.status_code == 500
        assert reply.json()["error"]["code"] == "mcp_response_too_large"
    assert client.post("/mcp", headers=HEADERS, json=rpc()).status_code == 200


def test_unavailable_issuer_preserves_device_api(station, tmp_path, monkeypatch):
    original, database, *_ = station
    settings = config(tmp_path).model_copy(update={"data_dir": database.path.parent})
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        {"sub": "operator"}, key, algorithm="RS256", headers={"kid": "new", "typ": "at+jwt"}
    )
    with TestClient(create_app(settings), base_url=BASE) as target:

        async def offline(request):
            raise httpx.ConnectError("unavailable")

        monkeypatch.setattr(
            target.app.state.mcp_auth._client, "_transport", httpx.MockTransport(offline)
        )
        response = target.post("/mcp", headers={"Authorization": "Bearer " + token}, json=rpc())
        assert response.status_code == 401 and DISCOVERY in response.headers["www-authenticate"]
        check_in(target, original.headers["authorization"])
        assert target.get("/health/ready").status_code == 200


def test_subject_budget(gateway):
    client, token = gateway
    for _ in range(30):
        assert client.post("/mcp", headers=HEADERS, json=rpc()).status_code == 200
    busy = client.post("/mcp", headers=HEADERS, json=rpc())
    assert busy.status_code == 429 and int(busy.headers["retry-after"]) > 0
    check_in(client, token)


@contextmanager
def serve(app, sock, directory):
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            ssl_certfile=str(directory / "cert.pem"),
            ssl_keyfile=str(directory / "key.pem"),
            log_config=None,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.02)
        assert server.started
        yield
    finally:
        server.should_exit = True
        thread.join(10)
        assert not thread.is_alive()


def test_tls_client(tmp_path, monkeypatch, station):
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1")
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    cert.private_key_pem.write_to_path(tmp_path / "key.pem")
    cert.cert_chain_pems[0].write_to_path(tmp_path / "cert.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "test"}
    with socket.socket() as sock, socket.socket() as issuer:
        for bound in (sock, issuer):
            bound.bind(("127.0.0.1", 0))
        url = f"https://127.0.0.1:{sock.getsockname()[1]}"
        idp = f"https://127.0.0.1:{issuer.getsockname()[1]}"
        mock = FastAPI()

        @mock.get("/keys")
        def keys():
            return {"keys": [jwk]}

        settings = config(tmp_path, url).model_copy(
            update={"mcp_issuer": idp, "mcp_jwks_url": idp + "/keys"}
        )
        original, db, _, device_id, release_id = station
        settings = settings.model_copy(update={"data_dir": db.path.parent})
        with db.session() as session, session.begin():
            deployment = Deployment(device_id=device_id, release_id=release_id)
            session.add(deployment)
        check_in(original, original.headers["authorization"])
        now = int(time.time())
        token = jwt.encode(
            {
                "sub": "operator",
                "client_id": "pilot",
                "aud": url + "/mcp",
                "iss": idp,
                "scope": " ".join(sorted(READ_SCOPES)),
                "iat": now,
                "exp": now + 120,
                "jti": str(uuid4()),
            },
            key,
            algorithm="RS256",
            headers={"kid": "test", "typ": "at+jwt"},
        )

        async def run():
            async with (
                httpx2.AsyncClient(
                    verify=ssl.create_default_context(),
                    trust_env=False,
                    headers={"Authorization": "Bearer " + token},
                ) as http,
                mcp.Client(streamable_http_client(url + "/mcp", http_client=http)) as sdk,
            ):
                tools = await sdk.list_tools()
                assert {t.name for t in tools.tools} == set(reads.TOOLS)
                inputs = {
                    "ota_device_get": {"device_id": device_id},
                    "ota_device_history": {"device_id": device_id},
                    "ota_release_get": {"release_id": release_id},
                    "ota_deployment_get": {"deployment_id": deployment.id},
                    "ota_deployment_check": {"device_id": device_id, "release_id": release_id},
                }
                assert len(tools.tools) == 9
                for tool in tools.tools:
                    result = await sdk.call_tool(tool.name, inputs.get(tool.name, {}))
                    assert not result.is_error, tool.name
                    assert result.structured_content == json.loads(result.content[0].text)
                    if tool.name == "ota_device_history":
                        assert len(result.structured_content["items"]) >= 2

        with serve(mock, issuer, tmp_path), serve(create_app(settings), sock, tmp_path):
            with httpx.Client(verify=ssl.create_default_context(), trust_env=False) as http:
                assert http.get(url + DISCOVERY).json()["authorization_servers"] == [idp]
                assert http.post(url + "/mcp", json=rpc()).status_code == 401
            asyncio.run(run())
            if os.environ.get("OTA_TEST_CODEX") == "1":
                codex_probe(tmp_path, url, token, device_id)


def codex_probe(directory, url, token, device_id):
    """Optional real agent client with temporary configuration and no model turn."""
    home = directory / "codex"
    home.mkdir()
    (home / "config.toml").write_text(
        f'[mcp_servers.pilot]\nurl="{url}/mcp"\nbearer_token_env_var="OTA_TEST_TOKEN"\n'
    )
    env = dict(
        os.environ,
        CODEX_HOME=str(home),
        CODEX_CA_CERTIFICATE=str(directory / "ca.pem"),
        NO_PROXY="127.0.0.1,localhost",
        OTA_TEST_TOKEN=token,
    )
    with subprocess.Popen(
        ["codex", "app-server"],
        cwd=home,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:

        def rpc_call(method, params, identifier=None):
            message = {"method": method, "params": params}
            if identifier is not None:
                message["id"] = identifier
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            if identifier is not None:
                for line in process.stdout:
                    reply = json.loads(line)
                    if reply.get("id") == identifier:
                        return reply["result"]
                raise RuntimeError("Codex client exited")

        timer = threading.Timer(40, process.kill)
        timer.start()
        try:
            rpc_call("initialize", {"clientInfo": {"name": "ota_test", "version": "1"}}, 1)
            rpc_call("initialized", {})
            inventory = rpc_call("mcpServerStatus/list", {"detail": "toolsAndAuthOnly"}, 2)
            assert "ota_devices_list" in str(inventory)
            thread = rpc_call(
                "thread/start",
                {"ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never"},
                3,
            )
            result = rpc_call(
                "mcpServer/tool/call",
                {
                    "threadId": thread["thread"]["id"],
                    "server": "pilot",
                    "tool": "ota_devices_list",
                    "arguments": {},
                },
                4,
            )
            assert not result["isError"]
            assert result["structuredContent"]["items"][0]["id"] == device_id
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()
