"""Human decisions must cross both the admin and writer-time auth boundaries."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.config import Settings
from app.db.models import AdminAudit, AdminSession, Device, MCPChange
from app.main import create_app
from app.mcp_server.context import Principal
from app.security.admin import COOKIE, digest
from app.security.admin_commands import create_admin
from app.services import write_transaction
from app.services.changes import propose

PROFILE = {
    "name": "<img src=x onerror=alert(1)>",
    "product": "meteo",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "test",
}


def change_settings(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "clients": {
                    "pilot": {
                        "subjects": ["operator"],
                        "scopes": ["ota:devices:read", "ota:devices:create", "ota:devices:revoke"],
                        "products": "*",
                        "device_ids": "*",
                    }
                }
            }
        )
    )
    return Settings(
        data_dir=tmp_path,
        public_base_url="https://ota.test",
        mcp_mode="propose",
        mcp_resource_url="https://ota.test/mcp",
        mcp_issuer="https://idp.test/",
        mcp_jwks_url="https://idp.test/keys",
        mcp_policy_file=policy,
    )


def proposal(app, action="device.create", payload=None):
    now = app.state.clock()
    principal = Principal(
        subject="operator",
        client_id="pilot",
        scopes=frozenset({"ota:devices:read", "ota:devices:create", "ota:devices:revoke"}),
        products=None,
        device_ids=None,
        issuer="https://idp.test/",
        expires_at=now + timedelta(minutes=10),
    )
    with write_transaction(app.state.database) as db:
        change = propose(
            db,
            principal,
            action,
            str(uuid4()),
            "<script>reason</script>",
            payload if payload is not None else PROFILE,
            str(uuid4()),
            now,
        )
        return change.id


@pytest.fixture
def review(tmp_path):
    clock = [datetime(2026, 12, 16, tzinfo=UTC)]
    app = create_app(change_settings(tmp_path), clock=lambda: clock[0])
    app.state.database.upgrade()
    create_admin(app.state.database, "admin", "web-test-only")
    with app.state.database.session() as db, db.begin():
        db.add(
            AdminSession(
                id=digest("session"),
                credential_id=1,
                csrf_digest=digest("csrf"),
                created_at=clock[0],
                expires_at=clock[0] + timedelta(hours=1),
            )
        )
    with TestClient(app, base_url="https://ota.test") as client:
        client.cookies.set(COOKIE, "session")
        client.cookies.set("__Host-ota_csrf", "csrf")
        client.headers["X-CSRF-Token"] = "csrf"
        yield client, app, clock


def test_escaped_detail_get_is_read_only_and_approve_is_idempotent(review):
    client, app, _ = review
    identifier = proposal(app)
    page = client.get(f"/admin/changes/{identifier}?confirm=true")
    assert page.status_code == 200
    assert "&lt;img" in page.text and "<img src=x" not in page.text
    assert "&lt;script&gt;reason" in page.text
    with app.state.database.session() as db:
        row = db.get(MCPChange, identifier)
        assert row.status == "pending"
        assert row.precondition_hash not in page.text and row.request_hash not in page.text
        assert db.scalar(select(Device)) is None
    endpoint = f"/api/v1/admin/changes/{identifier}/approve"
    assert client.get(endpoint).status_code == 405
    assert client.post(endpoint, json={}).json()["status"] == "applied"
    assert client.post(endpoint, json={}).json()["status"] == "applied"
    with app.state.database.session() as db:
        devices = list(db.scalars(select(Device)))
        assert len(devices) == 1 and devices[0].token_digest is None


def test_reject_requires_reason_and_audits(review):
    client, app, _ = review
    identifier = proposal(app)
    endpoint = f"/api/v1/admin/changes/{identifier}/reject"
    assert client.post(endpoint, json={"reason": "  "}).status_code == 422
    assert client.post(endpoint, json={"reason": "Unwanted station"}).json()["status"] == "rejected"
    with app.state.database.session() as db:
        assert db.scalar(select(Device)) is None
        assert any(row.reason == "Unwanted station" for row in db.scalars(select(AdminAudit)))


def test_csrf_logout_expiry_and_mode(review):
    client, app, clock = review
    identifier = proposal(app)
    endpoint = f"/api/v1/admin/changes/{identifier}/approve"
    assert client.post(endpoint, json={}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    app.state.settings.mcp_mode = "read"
    assert client.post(endpoint, json={}).status_code == 404
    app.state.settings.mcp_mode = "propose"
    clock[0] += timedelta(hours=2)
    assert client.post(endpoint, json={}).status_code == 401
    clock[0] -= timedelta(hours=2)
    assert (
        client.post(
            "/admin/logout", data={"csrf_token": "csrf"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert client.post(endpoint, json={}).status_code == 401


@pytest.mark.parametrize("invalidate", ["logout", "csrf", "expiry"])
def test_auth_rechecked_after_waiting_for_writer(review, monkeypatch, invalidate):
    client, app, clock = review
    identifier = proposal(app)
    original = write_transaction

    @contextmanager
    def raced(database):
        # Dependency auth already succeeded. Invalidation wins the writer lock.
        with original(database) as db:
            if invalidate == "logout":
                db.execute(delete(AdminSession))
            elif invalidate == "csrf":
                session = db.get(AdminSession, digest("session"))
                assert session is not None
                session.csrf_digest = digest("changed")
            else:
                clock[0] += timedelta(hours=2)
        with original(database) as db:
            yield db

    monkeypatch.setattr("app.security.changes.write_transaction", raced)
    response = client.post(f"/api/v1/admin/changes/{identifier}/approve", json={})
    assert response.status_code == (403 if invalidate == "csrf" else 401)
    with app.state.database.session() as db:
        assert db.get(MCPChange, identifier).status == "pending"
        assert db.scalar(select(Device)) is None


def test_expired_and_policy_conflicts_commit_terminal_status(review):
    client, app, clock = review
    expired = proposal(app)
    clock[0] += timedelta(minutes=11)
    response = client.post(f"/api/v1/admin/changes/{expired}/approve", json={})
    assert response.status_code == 409 and response.json()["error"]["code"] == "change_expired"
    denied = proposal(app)
    app.state.settings.mcp_policy_file.write_text('{"clients":{}}')
    assert client.post(f"/api/v1/admin/changes/{denied}/approve", json={}).status_code == 409
    with app.state.database.session() as db:
        assert db.get(MCPChange, expired).status == "expired"
        assert db.get(MCPChange, denied).status == "stale"
        assert db.scalar(select(Device)) is None


def test_list_keyset_with_equal_timestamps_and_expiry(review):
    client, app, clock = review
    identifiers = {proposal(app) for _ in range(3)}
    first = client.get("/admin/changes?limit=2")
    import re

    links = re.findall(r'href="(/admin/changes/[a-f0-9-]+)"', first.text)
    match = re.search(r'href="(\?[^\"]+)"', first.text)
    assert match is not None
    next_link = match.group(1).replace("&amp;", "&")
    second = client.get("/admin/changes" + next_link)
    links += re.findall(r'href="(/admin/changes/[a-f0-9-]+)"', second.text)
    assert len(links) == 3 and {link.rsplit("/", 1)[1] for link in links} == identifiers
    assert client.get("/admin/changes?cursor=broken").status_code == 422
    clock[0] += timedelta(minutes=11)
    assert "expired" in client.get("/admin/changes").text
