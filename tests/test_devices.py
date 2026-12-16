import re
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Device
from app.errors import APIError
from app.main import create_app
from app.security.admin_commands import create_admin
from app.security.device import authenticate_device


@pytest.fixture
def registry(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    create_admin(database, "owner", "device-test-password")
    now = datetime(2026, 12, 14, tzinfo=UTC)
    app = create_app(settings, clock=lambda: now)
    with TestClient(app, base_url="https://ota.test") as client:
        page = client.get("/admin/login")
        csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        assert (
            client.post(
                "/admin/login",
                data={
                    "username": "owner",
                    "password": "device-test-password",
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        yield client, database, now
    database.dispose()


def register(client):
    return client.post(
        "/api/v1/admin/devices",
        json={
            "name": "weather",
            "product": "meteo",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "prod",
            "min_ota_battery_mv": 3600,
        },
        headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
    )


def test_credential_rotation_revocation_and_history(registry):
    client, database, _now = registry
    one = register(client)
    two = register(client)
    assert one.status_code == two.status_code == 201
    one, two = one.json(), two.json()
    assert one["token"] != two["token"]
    with database.session() as session:
        assert authenticate_device(f"Bearer {one['token']}", session).id == one["id"]
        assert authenticate_device(f"Bearer {two['token']}", session).id == two["id"]
    for path in ("/api/v1/admin/devices", f"/api/v1/admin/devices/{one['id']}"):
        response = client.get(path)
        assert response.status_code == 200
        assert "token" not in response.text and "digest" not in response.text
    headers = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}
    changed = client.post(f"/api/v1/admin/devices/{one['id']}/rotate-token", headers=headers)
    assert changed.status_code == 200
    with database.session() as session:
        with pytest.raises(APIError):
            authenticate_device(f"Bearer {one['token']}", session)
        assert authenticate_device(f"Bearer {changed.json()['token']}", session).id == one["id"]
    for _ in range(2):
        assert (
            client.post(
                f"/api/v1/admin/devices/{one['id']}/revoke-token", headers=headers
            ).status_code
            == 204
        )
    with database.session() as session:
        assert session.get(Device, one["id"]) is not None
        with pytest.raises(APIError):
            authenticate_device(f"Bearer {changed.json()['token']}", session)
        assert authenticate_device(f"Bearer {two['token']}", session).id == two["id"]
        records = list(session.scalars(select(AdminAudit).where(AdminAudit.object_id == one["id"])))
        assert len(records) == 3
        assert all(one["token"] not in str(record.change_json) for record in records)


def test_pagination_contact_state_and_protection(registry):
    client, database, now = registry
    first, second = register(client).json(), register(client).json()
    page = client.get("/api/v1/admin/devices", params={"limit": 1}).json()
    next_page = client.get(
        "/api/v1/admin/devices",
        params={
            "limit": 1,
            "cursor": page["next_cursor"],
        },
    ).json()
    assert {page["items"][0]["id"], next_page["items"][0]["id"]} == {first["id"], second["id"]}
    assert next_page["next_cursor"] is None
    with database.session() as session, session.begin():
        session.get(Device, first["id"]).last_seen_at = now - timedelta(minutes=61)
        device = session.get(Device, second["id"])
        device.last_seen_at = now - timedelta(minutes=60)
        device.observed_build = 42
        device.observed_artifact_sha256 = "a" * 64
    assert (
        client.get("/api/v1/admin/devices", params={"state": "offline"}).json()["items"][0]["id"]
        == first["id"]
    )
    detail = client.get(f"/api/v1/admin/devices/{second['id']}").json()
    assert detail["contact_state"] == "online"
    assert detail["observed_firmware"]["build"] == 42
    assert detail["last_confirmed_firmware"] is None
    assert client.get(f"/api/v1/admin/devices/{uuid4()}").status_code == 404
    assert client.get("/api/v1/admin/devices", params={"limit": 101}).status_code == 422
    assert client.post(f"/api/v1/admin/devices/{first['id']}/revoke-token").status_code == 403
    client.cookies.clear()
    assert (
        client.get(
            "/api/v1/admin/devices", headers={"Authorization": f"Bearer {first['token']}"}
        ).status_code
        == 401
    )


def test_creation_and_rotation_roll_back_when_audit_fails(registry):
    client, database, _now = registry
    with patch(
        "app.services.devices.record_admin_change", side_effect=OSError("audit unavailable")
    ):
        assert register(client).status_code == 503
    with database.session() as session:
        assert session.scalar(select(Device)) is None
    device = register(client).json()
    with patch(
        "app.services.devices.record_admin_change", side_effect=OSError("audit unavailable")
    ):
        response = client.post(
            f"/api/v1/admin/devices/{device['id']}/rotate-token",
            headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
        )
        assert response.status_code == 503
        assert "token" not in response.json()
    with database.session() as session:
        assert authenticate_device(f"Bearer {device['token']}", session).id == device["id"]
        for value in (None, "Basic xyz", "Bearer invalid", "Bearer " + "á" * 43):
            with pytest.raises(APIError) as failure:
                authenticate_device(value, session)
            assert failure.value.status_code == 401


@pytest.mark.parametrize("operation", ["create", "rotate", "revoke"])
def test_direct_device_service_rolls_back_domain_and_audit(station, operation):
    from app.schemas import DeviceCreate
    from app.services import Actor, devices, write_transaction

    _client, database, clock, device_id, _release_id = station
    body = DeviceCreate(
        name="new station",
        product="meteo",
        hardware_revision="v1",
        chip="esp32",
        ota_layout="ab",
        signing_profile="prod",
    )
    with database.session() as db:
        original_digest = db.get(Device, device_id).token_digest
    with (
        patch("app.services.devices.record_admin_change", side_effect=OSError("audit failed")),
        pytest.raises(OSError),
        write_transaction(database) as db,
    ):
        if operation == "create":
            devices.create_device(db, body, actor=Actor("agent:station-test"), now=clock[0])
        elif operation == "rotate":
            devices.rotate_token(db, device_id, actor=Actor("agent:station-test"), now=clock[0])
        else:
            devices.revoke_token(db, device_id, actor=Actor("agent:station-test"), now=clock[0])
    with database.session() as db:
        assert len(list(db.scalars(select(Device)))) == 1
        assert db.get(Device, device_id).token_digest == original_digest
        assert db.scalar(select(AdminAudit)) is None


def test_direct_device_service_uses_supplied_actor_time_and_caller_transaction(station):
    from app.schemas import DeviceCreate
    from app.services import Actor, devices, write_transaction

    _client, database, clock, _device_id, _release_id = station
    actor = Actor("agent:station-test")
    body = DeviceCreate(
        name="new station",
        product="meteo",
        hardware_revision="v1",
        chip="esp32",
        ota_layout="ab",
        signing_profile="prod",
    )
    with write_transaction(database) as db:
        created = devices.create_device(db, body, actor=actor, now=clock[0])
        devices.revoke_token(db, created["id"], actor=actor, now=clock[0])
        devices.revoke_token(db, created["id"], actor=actor, now=clock[0])
        rotated = devices.rotate_token(db, created["id"], actor=actor, now=clock[0])
        assert rotated["token"] != created["token"]
        assert db.in_transaction()
    with database.session() as db:
        audits = list(db.scalars(select(AdminAudit).where(AdminAudit.object_id == created["id"])))
        assert [row.action for row in audits] == [
            "device.create",
            "device.revoke_token",
            "device.rotate_token",
        ]
        assert all(row.actor == actor.name and row.received_at == clock[0] for row in audits)
        assert devices.detail_device(db, created["id"], now=clock[0])["credentials_active"]
        assert authenticate_device(f"Bearer {rotated['token']}", db).id == created["id"]


def test_device_http_errors_and_no_secret_responses(registry):
    client, _database, _now = registry
    assert client.get("/api/v1/admin/devices", params={"cursor": "broken"}).status_code == 422
    assert client.get("/api/v1/admin/devices/not-a-uuid").status_code == 422
    headers = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}
    for action in ("rotate-token", "revoke-token"):
        response = client.post(f"/api/v1/admin/devices/{uuid4()}/{action}", headers=headers)
        assert response.status_code == 404
        assert "token" not in response.json()
    created = register(client).json()
    response = client.post(f"/api/v1/admin/devices/{created['id']}/revoke-token", headers=headers)
    assert response.status_code == 204 and response.content == b""
