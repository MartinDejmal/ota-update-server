"""Exercise signed agent requests and browser decisions against one database."""

import json
import re
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Device, MCPChange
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


def approve(client, identifier):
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
