import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Attempt, Deployment, Device, Offer, Release
from app.main import create_app
from app.security.admin_commands import create_admin


@pytest.fixture
def setup(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    create_admin(database, "owner", "test-password")
    app = create_app(settings, clock=lambda: datetime(2026, 12, 14, tzinfo=UTC))
    with TestClient(app, base_url="https://ota.test") as client:
        page = client.get("/admin/login")
        csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        client.post(
            "/admin/login",
            data={"username": "owner", "password": "test-password", "csrf_token": csrf},
        )
        headers = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}
        compatibility = {
            "product": "meteo",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "test",
        }
        device = Device(name="test", observed_build=1, **compatibility)
        release = Release(
            build=2,
            version="v2",
            artifact_sha256="b" * 64,
            storage_key="b" * 64 + ".bin",
            size=4,
            **compatibility,
        )
        (settings.firmware_dir / release.storage_key).write_bytes(b"data")
        with database.session() as db, db.begin():
            db.add_all([device, release])
        yield client, database, headers, device.id, release.id
    database.dispose()


def create(setup):
    client, _, headers, device_id, release_id = setup
    return client.post(
        "/api/v1/admin/deployments",
        headers=headers,
        json={"device_id": device_id, "release_id": release_id},
    )


def test_assignment_cancel_and_history(setup):
    client, database, headers, device_id, _ = setup
    assert client.post("/api/v1/admin/deployments", json={}).status_code == 403
    result = create(setup)
    assert result.status_code == 201, result.text
    identifier = result.json()["id"]
    assert create(setup).status_code == 409
    with database.session() as db, db.begin():
        offer = Offer(
            deployment_id=identifier,
            expires_at=datetime(2027, 1, 1, tzinfo=UTC),
            manifest={},
        )
        db.add(offer)
        db.flush()
        attempt = Attempt(
            offer_id=offer.id,
            deployment_id=identifier,
            device_id=device_id,
            body_digest="d" * 64,
            from_firmware={"build": 1},
            to_firmware={"build": 2},
        )
        db.add(attempt)
        db.flush()
        attempt_id = attempt.id
    url = f"/api/v1/admin/deployments/{identifier}"
    assert client.get(url).json()["control_state"] == "active"
    first = client.post(url + "/cancel", headers=headers, json={"reason": "stop"})
    second = client.post(url + "/cancel", headers=headers, json={"reason": "other"})
    assert first.json() == second.json()
    assert first.json()["result_state"] == "pending"
    assert create(setup).status_code == 201
    with database.session() as db:
        audits = list(
            db.scalars(select(AdminAudit).where(AdminAudit.action == "deployment.cancel"))
        )
        assert len(audits) == 1
        assert db.get(Deployment, identifier).device_id == device_id
        assert db.get(Attempt, attempt_id).status == "started"
        assert db.get(Attempt, attempt_id).deployment_id == identifier
    assert client.get(f"/api/v1/admin/deployments/{uuid4()}").status_code == 404


@pytest.mark.parametrize(
    "field,value", [("hardware_revision", "v2"), ("observed_build", 3), ("ota_slot_size", 3)]
)
def test_assignment_rejects_incompatible_device(setup, field, value):
    _, database, _, device_id, _ = setup
    with database.session() as db, db.begin():
        setattr(db.get(Device, device_id), field, value)
    assert create(setup).status_code == 409
    with database.session() as db:
        assert db.scalar(select(Deployment)) is None


def test_withdrawn_release_not_assigned(setup):
    _, database, _, _, release_id = setup
    with database.session() as db, db.begin():
        db.get(Release, release_id).state = "withdrawn"
    assert create(setup).status_code == 409


def test_missing_artifact_and_same_hash_are_not_assigned(setup):
    client, database, _, device_id, release_id = setup
    with database.session() as db, db.begin():
        db.get(Device, device_id).observed_artifact_sha256 = "b" * 64
    assert create(setup).json()["error"]["code"] == "already_running"
    with database.session() as db, db.begin():
        db.get(Device, device_id).observed_artifact_sha256 = None
        key = db.get(Release, release_id).storage_key
    artifact = client.app.state.storage.firmware_dir / key
    artifact.unlink()
    result = create(setup)
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "release_unavailable"


def test_completed_assignment_cannot_be_cancelled(setup):
    client, database, headers, _, _ = setup
    result = create(setup)
    assert result.status_code == 201
    identifier = result.json()["id"]
    with database.session() as db, db.begin():
        deployment = db.get(Deployment, identifier)
        deployment.control_state = "completed"
        deployment.result_state = "confirmed"
    response = client.post(
        f"/api/v1/admin/deployments/{identifier}/cancel",
        headers=headers,
        json={"reason": "stop"},
    )
    assert response.status_code == 409
    assert (
        client.get(f"/api/v1/admin/deployments/{identifier}").json()["result_state"] == "confirmed"
    )


def test_concurrent_assignment_and_stable_pages(setup):
    client, database, _headers, device_id, release_id = setup
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(setup), range(2)))
    assert sorted(result.status_code for result in results) == [201, 409]
    with database.session() as db, db.begin():
        for _ in range(3):
            db.add(
                Deployment(
                    device_id=device_id,
                    release_id=release_id,
                    control_state="cancelled",
                    created_at=datetime(2026, 12, 14, tzinfo=UTC),
                )
            )
    ids = []
    cursor = None
    while True:
        params = {"limit": 1, "device_id": device_id}
        if cursor:
            params["cursor"] = cursor
        result = client.get("/api/v1/admin/deployments", params=params)
        assert result.status_code == 200
        ids.extend(item["id"] for item in result.json()["items"])
        cursor = result.json()["next_cursor"]
        if cursor is None:
            break
    assert len(set(ids)) == len(ids) == 4
    assert (
        client.get("/api/v1/admin/deployments?state=active").json()["items"][0]["device_id"]
        == device_id
    )


def test_read_only_detail_preserves_stale_attempt_and_http_expires(setup):
    from datetime import timedelta

    from app.services.deployments import deployment_detail

    client, database, _, device_id, _ = setup
    identifier = create(setup).json()["id"]
    now = client.app.state.clock()
    stale_at = now - timedelta(seconds=client.app.state.settings.attempt_idle_timeout_seconds)
    with database.session() as db, db.begin():
        offer = Offer(deployment_id=identifier, expires_at=now, manifest={})
        db.add(offer)
        db.flush()
        attempt = Attempt(
            offer_id=offer.id,
            deployment_id=identifier,
            device_id=device_id,
            body_digest="d" * 64,
            from_firmware={"build": 1},
            to_firmware={"build": 2},
            started_at=stale_at,
            last_activity_at=stale_at,
        )
        db.add(attempt)
        db.flush()
        attempt_id = attempt.id

    def snapshot(db):
        # Every table, including audit and all attempt/deployment fields.
        return {
            table.name: sorted(repr(tuple(row)) for row in db.execute(table.select()))
            for table in Deployment.metadata.sorted_tables
        }

    with database.session() as db:
        before = snapshot(db)
    # Commit deliberately: rollback on session close must not conceal mutations.
    with database.session() as db, db.begin():
        detail = deployment_detail(db, identifier, client.app.state.settings, now)
        assert detail.timeout_due is True
        assert detail.observed_at == now
        assert detail.retry_block == "attempt_active"
        assert detail.result_state == "pending"
        assert snapshot(db) == before
    with database.session() as db:
        assert snapshot(db) == before

    response = client.get(f"/api/v1/admin/deployments/{identifier}")
    assert response.status_code == 200
    assert response.json()["retry_block"] == "attempt_result_unknown"
    assert response.json()["result_state"] == "unknown"
    assert "timeout_due" not in response.json()
    assert "observed_at" not in response.json()
    with database.session() as db:
        assert db.get(Attempt, attempt_id).status == "unknown"
        assert db.get(Attempt, attempt_id).closed_at == now
        assert db.get(Deployment, identifier).result_state == "unknown"
        assert snapshot(db)["admin_audit"] == before["admin_audit"]


def test_timeout_belongs_only_to_the_observed_deployment(setup):
    from datetime import timedelta

    from app.services.deployments import deployment_detail

    client, database, headers, device_id, _ = setup
    old_id = create(setup).json()["id"]
    client.post(
        f"/api/v1/admin/deployments/{old_id}/cancel", headers=headers, json={"reason": "stop"}
    )
    new_id = create(setup).json()["id"]
    now = client.app.state.clock()
    settings = client.app.state.settings
    with database.session() as db, db.begin():
        offer = Offer(deployment_id=new_id, expires_at=now, manifest={})
        db.add(offer)
        db.flush()
        db.add(
            Attempt(
                offer_id=offer.id,
                deployment_id=new_id,
                device_id=device_id,
                body_digest="d" * 64,
                from_firmware={"build": 1},
                to_firmware={"build": 2},
                last_activity_at=now - timedelta(seconds=settings.attempt_idle_timeout_seconds),
            )
        )
    with database.session() as db:
        assert not deployment_detail(db, old_id, settings, now).timeout_due
        assert deployment_detail(db, new_id, settings, now).timeout_due


def test_service_create_uses_explicit_actor_and_transaction_rollback(setup):
    from uuid import UUID

    from app.services import Actor, write_transaction
    from app.services.deployments import create_deployment

    client, database, _, device_id, release_id = setup
    with pytest.raises(RuntimeError, match="rollback"), write_transaction(database) as db:
        create_deployment(
            db,
            Actor(name="integration:test"),
            UUID(device_id),
            UUID(release_id),
            client.app.state.storage.firmware_dir,
            client.app.state.clock(),
        )
        raise RuntimeError("rollback")
    with database.session() as db:
        assert db.scalar(select(Deployment)) is None
        assert db.scalar(select(AdminAudit).where(AdminAudit.action == "deployment.create")) is None
    with write_transaction(database) as db:
        create_deployment(
            db,
            Actor(name="integration:test"),
            UUID(device_id),
            UUID(release_id),
            client.app.state.storage.firmware_dir,
            client.app.state.clock(),
        )
    with database.session() as db:
        audit = db.scalar(select(AdminAudit).where(AdminAudit.action == "deployment.create"))
        assert audit.actor == "integration:test"
        assert audit.received_at == client.app.state.clock()
