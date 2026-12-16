"""Release approvals stage outside transactions and recheck all authority afterward."""

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from test_change_web import change_settings
from test_firmware_upload import image_bytes

from app.db.models import AdminSession, Deployment, Device, MCPChange, Release
from app.errors import APIError
from app.main import create_app
from app.mcp_server.context import Principal
from app.security.admin import COOKIE, digest
from app.security.admin_commands import create_admin
from app.services import write_transaction
from app.services.changes import propose

SCOPES = frozenset(
    {
        "ota:releases:read",
        "ota:releases:import",
        "ota:releases:edit",
        "ota:releases:withdraw",
    }
)
METADATA = {
    "product": "meteo",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "test",
    "build": 1,
    "version": "1.0",
    "notes": "<script>notes</script>",
}


@pytest.fixture
def release_review(tmp_path, monkeypatch):
    settings = change_settings(tmp_path)
    settings.data_dir = tmp_path / "data"
    policy = json.loads(settings.mcp_policy_file.read_text())
    policy["clients"]["pilot"]["scopes"] = sorted(SCOPES)
    settings.mcp_policy_file.write_text(json.dumps(policy))
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    settings.mcp_inbox_dir = inbox
    monkeypatch.setattr(
        "app.firmware.inbox._trusted_readonly", lambda directory, descriptor=None: True
    )
    clock = [datetime(2026, 12, 16, tzinfo=UTC)]
    app = create_app(settings, clock=lambda: clock[0])
    app.state.database.upgrade()
    create_admin(app.state.database, "admin", "web-test-only")
    with write_transaction(app.state.database) as db:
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
        client.headers["X-CSRF-Token"] = "csrf"
        yield client, app, clock
    app.state.database.dispose()


def proposal(app, action="release.import", payload=None):
    now = app.state.clock()
    if payload is None:
        artifact = str(uuid4())
        image = image_bytes()
        (app.state.settings.mcp_inbox_dir / f"{artifact}.bin").write_bytes(image)
        payload = {
            "artifact_id": artifact,
            "expected_sha256": hashlib.sha256(image).hexdigest(),
            "expected_size": len(image),
            "metadata": METADATA,
        }
    principal = Principal(
        subject="operator",
        client_id="pilot",
        scopes=SCOPES,
        products=None,
        device_ids=None,
        issuer="https://idp.test/",
        expires_at=now + timedelta(minutes=10),
    )
    with write_transaction(app.state.database) as db:
        return propose(
            db, principal, action, str(uuid4()), "Review release", payload, str(uuid4()), now
        ).id


def approve(client, identifier):
    return client.post(f"/api/v1/admin/changes/{identifier}/approve", json={})


def test_import_review_and_success_are_precise_escaped_and_idempotent(release_review):
    client, app, _ = release_review
    identifier = proposal(app)
    page = client.get(f"/admin/changes/{identifier}")
    assert page.status_code == 200
    for value in ("meteo", "v1", "esp32", "ab", "test", "1.0", "artifact_id", "sha256"):
        assert value in page.text
    assert "&lt;script&gt;notes" in page.text and "<script>notes" not in page.text
    response = approve(client, identifier)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "applied"
    assert approve(client, identifier).json()["status"] == "applied"
    with app.state.database.session() as db:
        releases = list(db.scalars(select(Release)))
        assert len(releases) == 1
        assert db.scalar(select(Deployment)) is None
        assert (app.state.settings.firmware_dir / releases[0].storage_key).exists()
        release_id = releases[0].id
    assert f"/admin/releases/{release_id}" in client.get(f"/admin/changes/{identifier}").text


@pytest.mark.parametrize("invalidate", ["logout", "csrf", "expiry", "policy", "mode"])
def test_authority_rechecked_after_preparation(release_review, monkeypatch, invalidate):
    from app.firmware.inbox import prepare_import

    client, app, clock = release_review
    identifier = proposal(app)

    @contextmanager
    def raced(state, payload):
        with prepare_import(state, payload) as prepared:
            # Preparation cannot hold SQLite's writer lock: an independent writer succeeds.
            with write_transaction(app.state.database) as db:
                if invalidate == "logout":
                    db.execute(delete(AdminSession))
                elif invalidate == "csrf":
                    db.get(AdminSession, digest("session")).csrf_digest = digest("changed")
            if invalidate == "expiry":
                clock[0] += timedelta(minutes=11)
            elif invalidate == "policy":
                app.state.settings.mcp_policy_file.write_text('{"clients":{}}')
            elif invalidate == "mode":
                app.state.settings.mcp_mode = "read"
            yield prepared

    monkeypatch.setattr("app.firmware.inbox.prepare_import", raced)
    response = approve(client, identifier)
    assert response.status_code == {"logout": 401, "csrf": 403, "mode": 404}.get(invalidate, 409)
    with app.state.database.session() as db:
        assert db.scalar(select(Release)) is None
        expected = {"expiry": "expired", "policy": "stale"}.get(invalidate, "pending")
        assert db.get(MCPChange, identifier).status == expected


@pytest.mark.parametrize(
    "code,status,terminal",
    [
        ("artifact_mismatch", 422, "failed"),
        ("upload_busy", 503, "pending"),
    ],
)
def test_preparation_errors_preserve_retry_for_transient_failures(
    release_review,
    monkeypatch,
    code,
    status,
    terminal,
):
    client, app, _ = release_review
    identifier = proposal(app)

    @contextmanager
    def broken(state, payload):
        raise APIError(status, code)
        yield  # pragma: no cover

    monkeypatch.setattr("app.firmware.inbox.prepare_import", broken)
    response = approve(client, identifier)
    assert response.status_code == (409 if terminal == "failed" else 503)
    with app.state.database.session() as db:
        assert db.get(MCPChange, identifier).status == terminal
        assert db.scalar(select(Release)) is None


@pytest.mark.parametrize("blocked", ["csrf", "expired", "policy", "rejected"])
def test_invalid_approval_never_stages(release_review, monkeypatch, blocked):
    client, app, clock = release_review
    identifier = proposal(app)
    if blocked == "csrf":
        client.headers["X-CSRF-Token"] = "wrong"
    elif blocked == "expired":
        clock[0] += timedelta(minutes=11)
    elif blocked == "policy":
        app.state.settings.mcp_policy_file.write_text('{"clients":{}}')
    else:
        client.post(f"/api/v1/admin/changes/{identifier}/reject", json={"reason": "No"})

    def forbidden(*args):
        pytest.fail("inbox must not be accessed")

    monkeypatch.setattr("app.firmware.inbox.prepare_import", forbidden)
    approve(client, identifier)


def test_notes_withdraw_assignment_impact_and_retained_result(release_review):
    client, app, _ = release_review
    imported = proposal(app)
    assert approve(client, imported).status_code == 200
    with app.state.database.session() as db:
        release_id = db.get(MCPChange, imported).result_json["id"]
    notes = proposal(
        app,
        "release.set_notes",
        {
            "release_id": release_id,
            "notes": "<img src=x onerror=alert(1)>new notes",
        },
    )
    page = client.get(f"/admin/changes/{notes}").text
    assert "&lt;img" in page and "<img src=x" not in page
    assert release_id in page and "1.0" in page
    assert approve(client, notes).status_code == 200
    with write_transaction(app.state.database) as db:
        device_id, deployment_id = str(uuid4()), str(uuid4())
        db.add(
            Device(
                id=device_id,
                name="station",
                token_digest=None,
                **{
                    key: METADATA[key]
                    for key in (
                        "product",
                        "hardware_revision",
                        "chip",
                        "ota_layout",
                        "signing_profile",
                    )
                },
            )
        )
        db.flush()
        db.add(Deployment(id=deployment_id, device_id=device_id, release_id=release_id))
    withdrawal = proposal(app, "release.withdraw", {"release_id": release_id})
    page = client.get(f"/admin/changes/{withdrawal}").text
    assert "active_deployment_count</dt><dd>1" in page
    assert deployment_id in page
    assert approve(client, withdrawal).status_code == 200
    with write_transaction(app.state.database) as db:
        assert db.get(Release, release_id).state == "withdrawn"
        assert db.get(Deployment, deployment_id).control_state == "active"
        change = db.get(MCPChange, imported)
        change.payload_json = None
        change.reason = None
    retained = client.get(f"/admin/changes/{imported}")
    assert retained.status_code == 200
    assert "Podrobnosti návrhu byly odstraněny." in retained.text
    assert f"/admin/releases/{release_id}" in retained.text
