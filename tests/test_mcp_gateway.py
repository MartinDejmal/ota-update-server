"""Gateway contract on the real application, including an isolated TLS client pilot."""

import asyncio
import base64
import hashlib
import json
import os
import secrets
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
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from firmware_fixture import image_bytes
from mcp.client.streamable_http import streamable_http_client
from playwright.sync_api import expect, sync_playwright
from test_checkin import payload

from app.config import Settings
from app.db import Database
from app.db.models import Deployment
from app.main import create_app
from app.mcp_server import reads
from app.mcp_server.auth import Auth
from app.mcp_server.context import READ_SCOPES, Principal
from app.security.admin_commands import create_admin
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
            async def record_sdk(request):
                version = request.headers.get("mcp-protocol-version")
                if version:
                    sdk_versions.add(version)

            sdk_versions = set()
            async with (
                httpx2.AsyncClient(
                    verify=ssl.create_default_context(),
                    trust_env=False,
                    headers={"Authorization": "Bearer " + token},
                    event_hooks={"request": [record_sdk]},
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
                assert sdk_versions
                print("SDK MCP", sorted(sdk_versions), "9 read calls OK")

        with serve(mock, issuer, tmp_path), serve(create_app(settings), sock, tmp_path):
            with httpx.Client(verify=ssl.create_default_context(), trust_env=False) as http:
                assert http.get(url + DISCOVERY).json()["authorization_servers"] == [idp]
                assert http.post(url + "/mcp", json=rpc()).status_code == 401
            asyncio.run(run())
            if os.environ.get("OTA_TEST_CODEX") == "1":
                with codex_client(tmp_path, url, token) as (inventory, call):
                    assert "ota_deployment_create" not in inventory
                    assert call("ota_devices_list", {})["items"][0]["id"] == device_id
        if os.environ.get("OTA_TEST_CODEX") == "1":
            # No issuer is running here. Exercise Codex's preconfigured Bearer transport.
            with socket.socket() as local:
                local.bind(("127.0.0.1", 0))
                endpoint = f"https://127.0.0.1:{local.getsockname()[1]}"
                secret = "mcp_" + secrets.token_hex(32)
                policy = json.loads(settings.mcp_policy_file.read_text())
                policy["clients"]["pilot"]["bearer_sha256"] = hashlib.sha256(
                    secret.encode()
                ).hexdigest()
                settings.mcp_policy_file.write_text(json.dumps(policy))
                static = Settings(
                    **(
                        settings.model_dump()
                        | {
                            "mcp_resource_url": endpoint + "/mcp",
                            "mcp_auth_mode": "bearer",
                            "mcp_issuer": None,
                            "mcp_jwks_url": None,
                        }
                    )
                )
                with (
                    serve(create_app(static), local, tmp_path),
                    codex_client(tmp_path, endpoint, secret) as (inventory, call),
                ):
                    assert "ota_deployment_create" not in inventory
                    assert call("ota_devices_list", {})["items"][0]["id"] == device_id
                    print("Codex static bearer over TLS without IdP OK")
            with socket.socket() as proposals, socket.socket() as keys_server:
                proposals.bind(("127.0.0.1", 0))
                keys_server.bind(("127.0.0.1", 0))
                with serve(mock, keys_server, tmp_path):
                    codex_acceptance(tmp_path, proposals, keys_server, key, monkeypatch)


@contextmanager
def codex_client(directory, url, token):
    """Optional real agent client with temporary configuration and no model turn."""
    home = directory / ("codex-" + str(uuid4()))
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
        encoding="utf-8",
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

        timer = threading.Timer(90, process.kill)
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
            next_id = 4

            def call(name, arguments):
                nonlocal next_id
                next_id += 1
                result = rpc_call(
                    "mcpServer/tool/call",
                    {
                        "threadId": thread["thread"]["id"],
                        "server": "pilot",
                        "tool": name,
                        "arguments": arguments,
                    },
                    next_id,
                )
                assert not result["isError"], name
                assert token not in json.dumps(result)
                return result["structuredContent"]

            yield str(inventory), call
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()


def codex_acceptance(directory, sock, issuer, key, monkeypatch):
    """Use a separate empty OTA instance, isolated Codex profile and pinned browser key."""
    url = f"https://127.0.0.1:{sock.getsockname()[1]}"
    idp = f"https://127.0.0.1:{issuer.getsockname()[1]}"
    inbox = directory / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(
        "app.firmware.inbox._trusted_readonly", lambda path, descriptor=None: path == inbox
    )
    settings = config(directory, url).model_copy(
        update={
            "mcp_mode": "propose",
            "mcp_issuer": idp,
            "mcp_jwks_url": idp + "/keys",
            "mcp_inbox_dir": inbox,
        }
    )
    scopes = [
        "ota:devices:read",
        "ota:devices:create",
        "ota:releases:read",
        "ota:releases:import",
        "ota:deployments:read",
        "ota:deployments:create",
        "ota:history:read",
    ]
    settings.mcp_policy_file.write_text(
        json.dumps(
            {
                "clients": {
                    "pilot": {
                        "subjects": ["operator"],
                        "scopes": scopes,
                        "products": ["sen66"],
                        "device_ids": "*",
                    }
                }
            }
        )
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": "operator",
            "client_id": "pilot",
            "aud": url + "/mcp",
            "iss": idp,
            "scope": " ".join(scopes),
            "iat": now,
            "exp": now + 180,
        },
        key,
        algorithm="RS256",
        headers={"kid": "test", "typ": "at+jwt"},
    )
    db = Database(settings)
    db.upgrade()
    create_admin(db, "admin", "isolated-approval-test")
    db.dispose()
    cert = x509.load_pem_x509_certificate((directory / "cert.pem").read_bytes())
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
    versions = set()
    app = create_app(settings)

    async def record_revision(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            version = dict(scope["headers"]).get(b"mcp-protocol-version")
            if version:
                versions.add(version.decode())
        await app(scope, receive, send)

    with (
        serve(record_revision, sock, directory),
        codex_client(directory, url, token) as (inventory, call),
        sync_playwright() as pw,
    ):
        assert "ota_deployment_create" in inventory and "ota_release_withdraw" not in inventory
        browser = pw.chromium.launch(
            channel=os.environ.get("OTA_BROWSER_CHANNEL"),
            args=["--ignore-certificate-errors-spki-list=" + pin],
        )
        page = browser.new_page(base_url=url)
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto("/admin/login")
        page.locator("[name=username]").fill("admin")
        page.locator("[name=password]").fill("isolated-approval-test")
        page.locator("form button").click()
        page.wait_for_url(url + "/admin")

        def approve(tool, args):
            request = args | {"request_id": str(uuid4()), "reason": "Isolated acceptance"}
            pending = call(tool, request)
            assert pending["status"] == "pending"
            change_id = pending["change_id"]
            assert pending["review_url"] == url + "/admin/changes/" + change_id
            page.goto(pending["review_url"])
            page.locator('button[value="approve"]').click()
            expect(page.locator("#change-status")).to_have_text("applied")
            applied = call("ota_change_get", {"change_id": change_id})
            assert applied["status"] == "applied"
            print(tool, "pending -> web approval -> applied")
            return applied["result"]["id"]

        profile = {
            "product": "sen66",
            "hardware_revision": "r1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "test",
        }
        device = approve("ota_device_create", profile | {"name": "lab"})
        page.get_by_role("link", name="Výsledná stanice:").click()
        page.locator("#rotate-token").click()
        credential = page.locator("[data-token]").inner_text()
        with httpx.Client(
            base_url=url,
            verify=ssl.create_default_context(),
            trust_env=False,
            headers={"Authorization": "Bearer " + credential},
        ) as station:
            assert station.post("/api/v1/check-in", json=payload()).json()["ota"] is None
            data = image_bytes()
            digest = hashlib.sha256(data).hexdigest()
            artifact = str(uuid4())
            part = inbox / "build.part"
            part.write_bytes(data)
            part.rename(inbox / (artifact + ".bin"))
            release = approve(
                "ota_release_import",
                {
                    "artifact_id": artifact,
                    "expected_sha256": digest,
                    "expected_size": len(data),
                    "metadata": profile | {"build": 2, "version": "1.0"},
                },
            )
            pair = {"device_id": device, "release_id": release}
            assert call("ota_deployment_check", pair)["allowed"]
            deployment = approve("ota_deployment_create", pair)
            query = {"deployment_id": deployment}
            assert call("ota_deployment_get", query)["result_state"] == "pending"
            body = payload()
            offer = station.post("/api/v1/check-in", json=body).json()["ota"]
            attempt = str(uuid4())
            assert (
                station.post(
                    "/api/v1/attempts",
                    json={
                        "attempt_id": attempt,
                        "offer_id": offer["offer_id"],
                        "from_firmware": body["firmware"],
                    },
                ).status_code
                == 201
            )
            assert offer["url"].startswith(url + "/")
            binary = station.get(offer["url"], params={"attempt_id": attempt})
            assert hashlib.sha256(binary.content).hexdigest() == digest == offer["sha256"]
            target = {k: offer[k] for k in ("build", "version", "sha256")}
            for sequence, status in enumerate(("image_verified", "confirmed"), 1):
                running = target if status == "confirmed" else body["firmware"]
                event = {
                    "attempt_id": attempt,
                    "event_id": str(uuid4()),
                    "sequence": sequence,
                    "status": status,
                    "running_firmware": running,
                }
                report = payload() | {"firmware": running, "events": [event]}
                assert station.post("/api/v1/check-in", json=report).json()[
                    "accepted_event_ids"
                ] == [event["event_id"]]
                detail = call("ota_deployment_get", query)
                assert detail["result_state"] == status
                assert bool(detail["confirmed_at"]) == (status == "confirmed")
            history = call("ota_device_history", query | {"device_id": device})
            assert any(row["status"] == "confirmed" for row in history["items"])
            assert credential not in json.dumps(history)
            assert versions
            print(
                "Codex MCP", sorted(versions), "SHA-256 OK, image_verified -> confirmed, history OK"
            )
        browser.close()
