import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from test_firmware_upload import image_bytes

from app.config import Settings
from app.db.models import Attempt, Deployment, Device, FirmwareObservation
from app.main import create_app
from app.security.admin_commands import create_admin


def test_firmware_assignment_check_in_and_token_rotation(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    now = datetime(2026, 12, 14, tzinfo=UTC)
    app = create_app(settings, clock=lambda: now)
    database = app.state.database
    database.upgrade()
    create_admin(database, "admin", "integration-test-only-password")
    compatibility = {
        "product": "meteo",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }

    with TestClient(app, base_url="https://ota.test") as admin:
        page = admin.get("/admin/login")
        form_csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
        assert (
            admin.post(
                "/admin/login",
                data={
                    "username": "admin",
                    "password": "integration-test-only-password",
                    "csrf_token": form_csrf,
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        csrf = {"X-CSRF-Token": admin.cookies.get("__Host-ota_csrf")}
        station = admin.post(
            "/api/v1/admin/devices", json={"name": "station", **compatibility}, headers=csrf
        )
        assert station.status_code == 201, station.text
        device_id, token = station.json()["id"], station.json()["token"]
        second = admin.post(
            "/api/v1/admin/devices", json={"name": "second", **compatibility}, headers=csrf
        )
        peer = {"Authorization": f"Bearer {second.json()['token']}"}

        import json

        upload = admin.post(
            "/api/v1/admin/releases",
            files={
                "file": ("application.bin", image_bytes()),
                "metadata": (None, json.dumps({"build": 42, "version": "1.0", **compatibility})),
            },
            headers=csrf,
        )
        assert upload.status_code == 201, upload.text
        release_id = upload.json()["id"]
        assignment = admin.post(
            "/api/v1/admin/deployments",
            json={"device_id": device_id, "release_id": release_id},
            headers=csrf,
        )
        assert assignment.status_code == 201, assignment.text
        deployment_id = assignment.json()["id"]
        check_in = {
            "request_id": str(uuid4()),
            "firmware": {"build": 41, "sha256": "a" * 64},
            "ota_slot_size": 1024 * 1024,
            "battery_mv": 3900,
            "reset_reason": "deep_sleep",
            "events": [],
        }
        authorization = {"Authorization": f"Bearer {token}"}
        offer = admin.post("/api/v1/check-in", json=check_in, headers=authorization)
        assert offer.status_code == 200, offer.text
        assert offer.json()["ota"]["release_id"] == release_id
        assert offer.json()["ota"]["sha256"] == upload.json()["sha256"]
        assert offer.json()["ota"]["deployment_id"] == deployment_id

        # Replay keys are scoped to the authenticated device.
        other = admin.post("/api/v1/check-in", json=check_in, headers=peer)
        assert other.status_code == 200
        assert other.json()["decision"] == "no_assignment"
        assert other.json()["ota"] is None

        now += timedelta(minutes=11)
        replay = admin.post("/api/v1/check-in", json=check_in, headers=authorization)
        assert replay.content == offer.content

        rotation = admin.post(f"/api/v1/admin/devices/{device_id}/rotate-token", headers=csrf)
        assert rotation.status_code == 200
        assert (
            admin.post("/api/v1/check-in", json=check_in, headers=authorization).status_code == 401
        )
        authorization = {"Authorization": f"Bearer {rotation.json()['token']}"}
        assert admin.post("/api/v1/check-in", json=check_in, headers=authorization).content == (
            offer.content
        )

        cancel = admin.post(
            f"/api/v1/admin/deployments/{deployment_id}/cancel",
            json={"reason": "pilot complete"},
            headers=csrf,
        )
        assert cancel.status_code == 200, cancel.text
        check_in["request_id"] = str(uuid4())
        assert (
            admin.post("/api/v1/check-in", json=check_in, headers=authorization).json()["ota"]
            is None
        )

        with database.session() as db:
            assert db.query(Attempt).count() == 0
            assert db.query(FirmwareObservation).filter_by(device_id=device_id).count() == 1
            assert db.get(Deployment, deployment_id).control_state == "cancelled"
            assert db.get(Device, device_id).last_confirmed_release_id is None
