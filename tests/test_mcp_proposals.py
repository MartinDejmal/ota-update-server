"""Exercise signed agent requests and browser decisions against one database."""

import hashlib
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from firmware_fixture import image_bytes
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Deployment, Device, MCPChange, Release
from app.main import create_app
from app.security.admin_commands import create_admin

BASE = "https://ota.test"
SCOPES = ["ota:devices:read", "ota:devices:create", "ota:devices:revoke"]
BODY = {
    "product": "sen66",
    "name": "lab",
    "chip": "esp32c3",
    "hardware_revision": "r1",
    "ota_layout": "ab",
    "signing_profile": "prod",
    "reason": "Pilot",
}


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "clients": {
                    "cli": {
                        "subjects": ["owner", "other"],
                        "products": ["sen66"],
                        "device_ids": "*",
                        "scopes": SCOPES,
                    }
                }
            }
        )
    )
    settings = Settings(
        public_base_url=BASE,
        data_dir=tmp_path / "data",
        mcp_mode="propose",
        mcp_issuer="https://issuer.test",
        mcp_resource_url=BASE + "/mcp",
        mcp_jwks_url="https://issuer.test/keys",
        mcp_policy_file=policy,
    )
    db = Database(settings)
    db.upgrade()
    create_admin(db, "admin", "temporary-password")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "k"}
    now = int(time.time())
    clock = [datetime.fromtimestamp(now, UTC)]
    with TestClient(create_app(settings, clock=lambda: clock[0]), base_url=BASE) as client:
        auth = client.app.state.mcp_auth
        monkeypatch.setattr(
            auth._client,
            "_transport",
            httpx.MockTransport(lambda request: httpx.Response(200, json={"keys": [jwk]})),
        )

        def rpc(name=None, args=None, subject="owner", scopes=SCOPES):
            token = jwt.encode(
                {
                    "iss": settings.mcp_issuer,
                    "aud": settings.mcp_resource_url,
                    "sub": subject,
                    "client_id": "cli",
                    "scope": " ".join(scopes),
                    "iat": now,
                    "exp": now + 120,
                },
                key,
                algorithm="RS256",
                headers={"typ": "at+jwt", "kid": "k"},
            )
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            if name:
                message.update(method="tools/call", params={"name": name, "arguments": args})
            return client.post(
                "/mcp",
                json=message,
                headers={
                    "Authorization": "Bearer " + token,
                    "MCP-Protocol-Version": "2025-06-18",
                    "Accept": "application/json, text/event-stream",
                },
            )

        yield client, db, rpc, settings, clock
    db.dispose()


def value(response):
    assert response.status_code == 200
    result = response.json()["result"]
    assert not result["isError"], result
    return result["structuredContent"]


def login(client):
    page = client.get("/admin/login")
    csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
    assert (
        client.post(
            "/admin/login",
            data={"username": "admin", "password": "temporary-password", "csrf_token": csrf},
            follow_redirects=False,
        ).status_code
        == 303
    )


def approve(client, identifier):
    login(client)
    return client.post(
        f"/api/v1/admin/changes/{identifier}/approve",
        json={},
        headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
    )


def test_agent_and_admin_end_to_end(pilot, caplog):
    client, db, rpc, _, clock = pilot
    tools = {t["name"]: t for t in rpc().json()["result"]["tools"]}
    assert set(tools) == {
        "ota_devices_list",
        "ota_device_get",
        "ota_device_create",
        "ota_device_revoke_token",
        "ota_change_get",
    }
    assert tools["ota_change_get"]["annotations"]["readOnlyHint"]
    assert not tools["ota_device_create"]["annotations"]["readOnlyHint"]
    assert tools["ota_device_revoke_token"]["annotations"]["destructiveHint"]
    assert not any("approve" in name for name in tools)
    body = BODY | {"request_id": str(uuid4())}
    assert rpc("ota_device_create", body, scopes=SCOPES[:1]).status_code == 403
    for extra in [{"reason": "  "}, {"confirm": True}, {"request_id": "invalid"}]:
        assert rpc("ota_device_create", body | extra).json()["result"]["isError"]
    created = value(rpc("ota_device_create", body))
    change_id = created["change_id"]
    assert created["review_url"] == BASE + "/admin/changes/" + change_id
    assert created["status"] == "pending" and created["result"] is None
    assert datetime.fromisoformat(created["expires_at"]) == clock[0] + timedelta(seconds=120)
    assert value(rpc("ota_device_create", body)) == created
    conflict = rpc("ota_device_create", body | {"name": "different"})
    assert conflict.json()["result"]["structuredContent"]["code"] == "idempotency_conflict"
    query = {"change_id": change_id}
    for options in ({"subject": "other"}, {"scopes": [SCOPES[0], SCOPES[2]]}):
        assert (
            rpc("ota_change_get", query, **options).json()["result"]["structuredContent"]["code"]
            == "not_found"
        )
    with db.session() as session:
        assert not session.scalar(select(Device))
    assert approve(client, change_id).json()["status"] == "applied"
    applied = value(rpc("ota_change_get", query))
    assert applied == value(rpc("ota_device_create", body))
    device_id = applied["result"]["id"]
    assert applied["result"] == {"id": device_id, "credentials_active": False}
    with db.session() as session:
        assert session.get(Device, device_id).token_digest is None
    token = client.post(
        f"/api/v1/admin/devices/{device_id}/rotate-token",
        headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
    ).json()["token"]
    with db.session() as session:
        digest = session.get(Device, device_id).token_digest
    revoke = {"request_id": str(uuid4()), "device_id": device_id, "reason": "retire"}
    pending = value(rpc("ota_device_revoke_token", revoke))
    assert pending["impact"]["device_id"] == device_id
    assert approve(client, pending["change_id"]).json()["status"] == "applied"
    final = value(rpc("ota_device_revoke_token", revoke))
    assert final["status"] == "applied"
    with db.session() as session:
        assert session.get(Device, device_id).token_digest is None
        audit = [a.change_json for a in session.scalars(select(AdminAudit))]
    evidence = json.dumps([created, applied, pending, final, audit]) + caplog.text
    for sensitive in [token, digest, "token_digest", "precondition_hash", "request_hash"]:
        assert sensitive not in evidence


def test_removed_policy_prevents_approval(pilot):
    client, db, rpc, settings, _ = pilot
    change = value(rpc("ota_device_create", BODY | {"request_id": str(uuid4())}))
    settings.mcp_policy_file.write_text('{"clients":{}}')
    assert rpc("ota_change_get", {"change_id": change["change_id"]}).status_code == 401
    assert approve(client, change["change_id"]).status_code == 409
    with db.session() as session:
        assert session.get(MCPChange, change["change_id"]).status == "stale"
        assert not session.scalar(select(Device))


@pytest.mark.parametrize("mode", ["read", "off"])
def test_mode_switch_invalidates_pending(pilot, mode):
    client, db, rpc, settings, _ = pilot
    change = value(rpc("ota_device_create", BODY | {"request_id": str(uuid4())}))
    with TestClient(
        create_app(settings.model_copy(update={"mcp_mode": mode})), base_url=BASE
    ) as disabled:
        assert disabled.get("/admin/changes").status_code == 404
    assert approve(client, change["change_id"]).status_code == 409
    with db.session() as session:
        assert session.get(MCPChange, change["change_id"]).error_code == "mcp_disabled"
        assert not session.scalar(select(Device))


RELEASE_SCOPES = ["ota:releases:" + scope for scope in ("read", "import", "edit", "withdraw")]


@pytest.fixture
def releases(pilot, monkeypatch, tmp_path):
    client, db, rpc, settings, _ = pilot
    path = tmp_path / "inbox"
    path.mkdir()
    settings.mcp_inbox_dir = path
    monkeypatch.setattr(
        "app.firmware.inbox._trusted_readonly", lambda directory, descriptor=None: directory == path
    )

    def policy(products="*", devices="*"):
        settings.mcp_policy_file.write_text(
            json.dumps(
                {
                    "clients": {
                        "cli": {
                            "subjects": ["owner"],
                            "scopes": RELEASE_SCOPES,
                            "products": products,
                            "device_ids": devices,
                        }
                    }
                }
            )
        )

    policy()
    data = image_bytes()
    body = {
        "request_id": str(uuid4()),
        "reason": "CI pilot",
        "artifact_id": str(uuid4()),
        "expected_size": len(data),
        "expected_sha256": hashlib.sha256(data).hexdigest(),
        "metadata": {
            "product": "sen66",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "test",
            "build": 1,
            "version": "1.0",
        },
    }
    source = path / (body["artifact_id"] + ".bin")
    source.write_bytes(data)

    def call(name=None, args=None, scopes=RELEASE_SCOPES):
        return rpc(name, args, scopes=scopes)

    return client, db, call, settings, policy, body, source


def test_release_catalog_enforces_inbox_policy_and_scopes(releases):
    _client, db, call, settings, policy, body, _source = releases
    tool = "ota_release_import"

    def names(scopes=RELEASE_SCOPES):
        return {t["name"] for t in call(scopes=scopes).json()["result"]["tools"]}

    assert {tool, "ota_change_get", "ota_release_set_notes", "ota_release_withdraw"} <= names()
    assert "ota_change_get" not in names(RELEASE_SCOPES[1:])
    assert call(tool, body, RELEASE_SCOPES[1:]).status_code == 403
    policy(["other"])
    assert "ota_release_withdraw" not in names()
    assert call("ota_release_withdraw", {}).status_code == 403
    assert call(tool, body).json()["result"]["isError"]
    policy(devices=[])
    assert "ota_release_withdraw" not in names()
    for extra in [
        {"path": "file.bin"},
        {"url": "https://ota.test"},
        {"base64": "AA=="},
        {"artifact_id": "../file"},
        {"expected_sha256": "x"},
        {"expected_size": settings.max_firmware_bytes + 1},
        {"metadata": body["metadata"] | {"file": "a.bin"}},
    ]:
        assert call(tool, body | extra).json()["result"]["isError"]
    settings.mcp_inbox_dir = None
    assert tool not in names()
    assert call(tool, body).json()["result"]["structuredContent"]["code"] == "unavailable"
    with db.session() as session:
        assert not session.scalar(select(MCPChange))


def test_release_proposals_via_mcp_and_web(releases, caplog):
    client, db, call, settings, policy, body, source = releases
    created = value(call("ota_release_import", body))
    assert created["impact"]["sha256"] == body["expected_sha256"]
    assert created["impact"]["artifact_id"] == body["artifact_id"]
    assert created["status"] == "pending"
    with db.session() as session:
        assert not session.scalar(select(Release))
    assert approve(client, created["change_id"]).json()["status"] == "applied"
    source.unlink()
    applied = value(call("ota_change_get", {"change_id": created["change_id"]}))
    identifier = applied["result"]["id"]
    assert value(call("ota_release_import", body)) == applied
    target = {"release_id": identifier, "reason": "review"}
    notes = "internal pilot notes"
    for tool, extra in [("ota_release_set_notes", {"notes": notes}), ("ota_release_withdraw", {})]:
        change = value(call(tool, target | extra | {"request_id": str(uuid4())}))
        assert change["impact"]["release_id"] == identifier
        if not extra:
            assert change["impact"]["active_deployment_count"] == 0
            policy(["sen66"])
            assert call("ota_change_get", {"change_id": change["change_id"]}).json()["result"][
                "isError"
            ]
            policy()
        response = client.post(
            f"/api/v1/admin/changes/{change['change_id']}/approve",
            json={},
            headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
        )
        assert response.json()["status"] == "applied"
        assert (
            value(call("ota_change_get", {"change_id": change["change_id"]}))["result"]["id"]
            == identifier
        )
    with db.session() as session:
        release = session.get(Release, identifier)
        assert release.notes == notes and release.state == "withdrawn"
        assert (settings.firmware_dir / release.storage_key).read_bytes() == image_bytes()
        assert not session.scalar(select(Deployment))
    again = call("ota_release_withdraw", target | {"request_id": str(uuid4())})
    assert again.json()["result"]["structuredContent"]["code"] == "release_unavailable"
    assert notes not in caplog.text


DEPLOY_READ = ["ota:devices:read", "ota:releases:read", "ota:deployments:read"]
DEPLOY_SCOPES = DEPLOY_READ + [
    "ota:deployments:create",
    "ota:deployments:cancel",
    "ota:deployments:retry",
    "ota:history:read",
]


@pytest.fixture
def deployment_pilot(pilot):
    client, _, rpc, settings, _ = pilot
    login(client)
    csrf = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}
    profile = {
        "product": "sen66",
        "hardware_revision": "r1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }
    device = client.post(
        "/api/v1/admin/devices", json=profile | {"name": "lab"}, headers=csrf
    ).json()
    release = client.post(
        "/api/v1/admin/releases",
        files={
            "file": ("application.bin", image_bytes()),
            "metadata": (None, json.dumps(profile | {"build": 2, "version": "1.0"})),
        },
        headers=csrf,
    ).json()
    pair = {"device_id": device["id"], "release_id": release["id"]}
    auth = {"Authorization": "Bearer " + device["token"]}

    def policy(ids):
        settings.mcp_policy_file.write_text(
            json.dumps(
                {
                    "clients": {
                        "cli": {
                            "subjects": ["owner"],
                            "scopes": DEPLOY_SCOPES,
                            "products": ["sen66"],
                            "device_ids": ids,
                        }
                    }
                }
            )
        )

    policy([device["id"]])

    def call(tool=None, args=None, scopes=DEPLOY_SCOPES):
        return rpc(tool, args, scopes=scopes)

    def decide_web(change):
        return client.post(
            f"/api/v1/admin/changes/{change['change_id']}/approve", json={}, headers=csrf
        )

    return client, call, pair, auth, policy, decide_web


def test_deployment_visibility_pilot_and_revocation(deployment_pilot):
    client, call, pair, auth, policy, decide_web = deployment_pilot
    catalog = {tool["name"]: tool for tool in call().json()["result"]["tools"]}
    assert catalog["ota_deployment_check"]["annotations"]["readOnlyHint"]
    for action in ["create", "retry", "cancel"]:
        assert not catalog["ota_deployment_" + action]["annotations"]["readOnlyHint"]
    tool = "ota_deployment_create"
    body = pair | {"request_id": str(uuid4()), "reason": "lab"}
    for scope in [*DEPLOY_READ, "ota:deployments:create"]:
        assert call(tool, body, [s for s in DEPLOY_SCOPES if s != scope]).status_code == 403
    check = value(call("ota_deployment_check", pair))
    assert check["reason"] == "ota_slot_size_unknown" and check["web_reason"] is None
    assert call(tool, body).json()["result"]["structuredContent"]["code"] == "ota_slot_size_unknown"
    assert call(tool, body | {"device_ids": [pair["device_id"]]}).json()["result"]["isError"]
    from test_checkin import payload

    assert client.post("/api/v1/check-in", json=payload(), headers=auth).status_code == 200
    assert value(call("ota_deployment_check", pair))["allowed"]
    proposal = value(call(tool, body))
    policy([])
    assert (
        call(tool, body | {"request_id": str(uuid4())}).json()["result"]["structuredContent"][
            "code"
        ]
        == "not_found"
    )
    assert decide_web(proposal).status_code == 409
    policy([pair["device_id"]])
    assert value(call("ota_change_get", {"change_id": proposal["change_id"]}))["status"] == "stale"
    assert value(call("ota_deployment_check", pair))["allowed"]


def test_deployment_signed_mcp_web_and_device(deployment_pilot):
    from test_checkin import payload
    from test_events import event

    client, call, pair, auth, _, decide_web = deployment_pilot

    def checkin(events=None):
        body = payload()
        body["events"] = events or []
        return client.post("/api/v1/check-in", json=body, headers=auth).json()

    def submit(action, params, scopes=DEPLOY_SCOPES):
        body = params | {"request_id": str(uuid4()), "reason": "Pilot <script>test</script>"}
        tool = "ota_deployment_" + action
        pending = value(call(tool, body, scopes))
        assert pending["status"] == "pending"
        page = client.get(pending["review_url"]).text
        assert "<script>test</script>" not in page
        assert all(v in page for v in pair.values())
        assert "a" * 64 in page and hashlib.sha256(image_bytes()).hexdigest() in page
        if action == "cancel":
            assert "Již stažený" in page and pending["impact"]["warning"]
            assert pending["impact"]["target_sha256"] is None
            assert pending["impact"]["current_build"] is None
        if action == "retry":
            assert pending["impact"]["retry_block"] == "retry_backoff"
        assert decide_web(pending).json()["status"] == "applied"
        applied = value(call("ota_change_get", {"change_id": pending["change_id"]}, scopes))
        assert value(call(tool, body, scopes)) == applied
        assert "reason" not in applied["result"]
        return applied

    assert checkin()["ota"] is None
    created = submit("create", pair)
    assert created["impact"]["device_count"] == 1
    assert created["result"]["result_state"] == "pending"
    deployment = {"deployment_id": created["result"]["id"]}
    page = client.get(created["review_url"]).text
    links = re.findall(r'href="([^"]+\?deployment_id=[^"]+)"', page)
    assert len(links) == 2
    for url in links:
        assert client.get(url).status_code == 200
    offer = checkin()["ota"]
    attempt = str(uuid4())
    assert (
        client.post(
            "/api/v1/attempts",
            headers=auth,
            json={
                "attempt_id": attempt,
                "offer_id": offer["offer_id"],
                "from_firmware": payload()["firmware"],
            },
        ).status_code
        == 201
    )
    failure = event(
        attempt,
        "failed",
        sequence=1,
        error_code="network_timeout",
        running_firmware=payload()["firmware"],
    )
    assert checkin([failure])["accepted_event_ids"] == [failure["event_id"]]
    retry = submit("retry", deployment | {"expected_generation": 0})
    assert retry["result"]["retry_generation"] == 1
    detail = value(call("ota_deployment_get", deployment))
    assert detail["retry_generation"] == 1 and detail["confirmed_at"] is None
    cancel = submit("cancel", deployment, ["ota:deployments:read", "ota:deployments:cancel"])
    assert cancel["result"]["control_state"] == "cancelled"
    assert checkin()["ota"] is None
    assert value(call("ota_device_history", deployment | {"device_id": pair["device_id"]}))["items"]


def test_web_and_approved_assignment_race(deployment_pilot):
    from test_checkin import payload

    client, call, pair, auth, _, decide_web = deployment_pilot
    assert client.post("/api/v1/check-in", json=payload(), headers=auth).status_code == 200
    pending = value(
        call("ota_deployment_create", pair | {"request_id": str(uuid4()), "reason": "race"})
    )
    barrier = Barrier(2, timeout=10)
    csrf = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}

    def manual():
        barrier.wait()
        return client.post("/api/v1/admin/deployments", json=pair, headers=csrf)

    with ThreadPoolExecutor(max_workers=1) as pool:
        web = pool.submit(manual)
        barrier.wait()
        approved = decide_web(pending)
        direct = web.result()
    assert (approved.status_code, direct.status_code) in {(200, 409), (409, 201)}
    conflict = direct if approved.is_success else approved
    assert conflict.json()["error"]["code"] == "active_deployment_exists"
    status = value(call("ota_change_get", {"change_id": pending["change_id"]}))
    assert status["status"] == ("applied" if approved.is_success else "stale")
    assert len(value(call("ota_deployments_list", {"state": "active"}))["items"]) == 1


def test_full_catalog_fits_gateway_budget(releases):
    from app.errors import MCP_RESPONSE_LIMIT
    from app.mcp_server import changes, reads
    from app.mcp_server.context import PROPOSE_SCOPES

    _, _, call, settings, _, _, _ = releases
    scopes = sorted(PROPOSE_SCOPES)
    settings.mcp_policy_file.write_text(
        json.dumps(
            {
                "clients": {
                    "cli": {
                        "subjects": ["owner"],
                        "scopes": scopes,
                        "products": "*",
                        "device_ids": "*",
                    }
                }
            }
        )
    )
    response = call(scopes=scopes)
    assert response.status_code == 200, response.text[:150]
    tools = response.json()["result"]["tools"]
    assert {t["name"] for t in tools} == reads.TOOLS.keys() | changes.TOOLS.keys()
    assert len(response.content) <= MCP_RESPONSE_LIMIT
    print(f"tools/list: {len(tools)} tools, {len(response.content)} bytes")


@pytest.mark.parametrize("rotate", [False, True])
def test_static_bearer_approval(tmp_path, rotate, caplog):
    policy = tmp_path / "policy.json"

    def issue():
        token = "mcp_" + secrets.token_hex(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        policy.write_text(
            json.dumps(
                {
                    "clients": {
                        "cli": {
                            "subjects": ["owner"],
                            "products": ["sen66"],
                            "device_ids": [],
                            "scopes": SCOPES[:2],
                            "bearer_sha256": digest,
                        }
                    }
                }
            )
        )
        return token, digest

    token, digest = issue()
    settings = Settings(
        public_base_url=BASE,
        data_dir=tmp_path / "data",
        mcp_mode="propose",
        mcp_auth_mode="bearer",
        mcp_resource_url=BASE + "/mcp",
        mcp_policy_file=policy,
    )
    db = Database(settings)
    db.upgrade()
    create_admin(db, "admin", "temporary-password")
    with TestClient(create_app(settings), base_url=BASE) as client:
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        }
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ota_device_create",
                "arguments": BODY | {"request_id": str(uuid4())},
            },
        }
        assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
        denied = client.post("/mcp", json=message)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"] == 'Bearer realm="mcp"'
        response = client.post("/mcp", headers=headers, json=message)
        change = value(response)
        assert change["status"] == "pending"
        if rotate:
            issue()
            assert client.post("/mcp", headers=headers, json=message).status_code == 401
        result = approve(client, change["change_id"])
        assert result.status_code == (409 if rotate else 200)
        with db.session() as session:
            assert session.get(MCPChange, change["change_id"]).status == (
                "stale" if rotate else "applied"
            )
            assert (session.scalar(select(Device)) is None) == rotate
        for sensitive in (token, digest):
            assert sensitive not in caplog.text + response.text + result.text
    db.dispose()
