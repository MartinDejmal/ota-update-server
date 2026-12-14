from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.db.models import Attempt, CheckIn, Deployment, Device, FirmwareObservation, Offer, Release
from app.main import create_app
from app.security.device import device_token_digest, new_device_token


@pytest.fixture
def station(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    token = new_device_token()
    compatibility = {
        "product": "meteo",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "prod",
    }
    device_id, release_id = str(uuid4()), str(uuid4())
    with database.session() as db, db.begin():
        db.add(
            Device(
                id=device_id,
                name="station",
                token_digest=device_token_digest(token),
                **compatibility,
            )
        )
        db.add(
            Release(
                id=release_id,
                build=2,
                version="2",
                artifact_sha256="b" * 64,
                size=4,
                storage_key="b" * 64 + ".bin",
                **compatibility,
            )
        )
    clock = [datetime(2026, 12, 14, tzinfo=UTC)]
    app = create_app(settings, clock=lambda: clock[0])
    with TestClient(
        app, base_url="https://ota.test", headers={"Authorization": f"Bearer {token}"}
    ) as client:
        (settings.firmware_dir / ("b" * 64 + ".bin")).write_bytes(b"test")
        yield client, database, clock, device_id, release_id
    database.dispose()


def payload():
    return {
        "request_id": str(uuid4()),
        "firmware": {"build": 1, "sha256": "a" * 64},
        "ota_slot_size": 1024,
        "events": [],
        "reset_reason": "deep_sleep",
    }


def assign(db, device_id, release_id):
    with db.session() as session, session.begin():
        deployment = Deployment(device_id=device_id, release_id=release_id)
        session.add(deployment)
    return deployment.id


def test_replay_conflict_expiration_and_observations(station):
    client, database, clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = payload()
    first = client.post("/api/v1/check-in", json=body)
    assert first.status_code == 200 and first.json()["decision"] == "offered"
    clock[0] += timedelta(hours=1)
    assert client.post("/api/v1/check-in", json=body).content == first.content
    conflicting = {**body, "rssi": -50}
    assert client.post("/api/v1/check-in", json=conflicting).status_code == 409
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(CheckIn)) == 1
        assert db.scalar(select(func.count()).select_from(Offer)) == 1
        assert db.scalar(select(func.count()).select_from(FirmwareObservation)) == 1
        assert db.get(Device, device_id).last_seen_at < clock[0]
    clock[0] = datetime(2026, 12, 21, tzinfo=UTC)
    assert (
        client.post("/api/v1/check-in", json=body).json()["ota"]["offer_id"]
        != first.json()["ota"]["offer_id"]
    )


def test_concurrent_replay_is_one_contact(station):
    client, database, _clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = payload()
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post("/api/v1/check-in", json=body), range(2)))
    assert responses[0].status_code == responses[1].status_code == 200
    assert responses[0].content == responses[1].content
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(CheckIn)) == 1
        assert db.scalar(select(func.count()).select_from(Offer)) == 1


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"battery_mv": None}, "battery_unknown"),
        ({"battery_mv": 100}, "battery_low"),
        ({"ota_slot_size": 1, "battery_mv": 5000}, "incompatible"),
        ({"firmware": {"build": 2, "sha256": "b" * 64}}, "already_running"),
    ],
)
def test_decisions(station, change, expected):
    client, database, _clock, device_id, release_id = station
    assign(database, device_id, release_id)
    with database.session() as db, db.begin():
        db.get(Device, device_id).min_ota_battery_mv = 3000
    result = client.post("/api/v1/check-in", json=payload() | change)
    assert result.status_code == 200 and result.json()["decision"] == expected
    assert result.json()["ota"] is None
    with database.session() as db:
        assert db.get(Device, device_id).last_confirmed_release_id is None
        assert db.scalar(select(func.count()).select_from(Offer)) == 0


def test_events_and_bad_auth_do_not_write(station):
    client, database, _clock, _device_id, _release_id = station
    body = payload()
    body["events"] = [
        {
            "event_id": str(uuid4()),
            "attempt_id": str(uuid4()),
            "sequence": 1,
            "status": "confirmed",
            "running_firmware": body["firmware"],
        }
    ]
    result = client.post("/api/v1/check-in", json=body)
    assert result.status_code == 409 and result.json()["error"]["code"] == "events_not_supported"
    assert (
        client.post(
            "/api/v1/check-in", json=payload(), headers={"Authorization": "Bearer bad"}
        ).status_code
        == 401
    )
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(CheckIn)) == 0


@pytest.mark.parametrize(
    ("status", "code", "elapsed", "expected"),
    [
        ("started", None, 100000, "attempt_active"),
        ("unknown", None, 100000, "attempt_result_unknown"),
        ("rolled_back", None, 100000, "release_blocked"),
        ("failed", "hash_mismatch", 100000, "release_blocked"),
        ("failed", "network_timeout", 100, "retry_backoff"),
        ("failed", "network_timeout", 21600, "offered"),
    ],
)
def test_attempt_policy(station, status, code, elapsed, expected):
    client, database, clock, device_id, release_id = station
    deployment_id = assign(database, device_id, release_id)
    offered = client.post("/api/v1/check-in", json=payload()).json()["ota"]
    with database.session() as db, db.begin():
        db.add(
            Attempt(
                offer_id=offered["offer_id"],
                device_id=device_id,
                deployment_id=deployment_id,
                body_digest="test",
                from_firmware={},
                to_firmware={},
                status=status,
                error_code=code,
                started_at=clock[0],
                last_activity_at=clock[0],
                closed_at=clock[0],
            )
        )
    clock[0] += timedelta(seconds=elapsed)
    result = client.post("/api/v1/check-in", json=payload())
    assert result.status_code == 200 and result.json()["decision"] == expected


def test_no_assignment_withdrawn_and_cancelled(station):
    client, database, _clock, device_id, release_id = station
    assert client.post("/api/v1/check-in", json=payload()).json()["decision"] == "no_assignment"
    deployment_id = assign(database, device_id, release_id)
    with database.session() as db, db.begin():
        db.get(Release, release_id).state = "withdrawn"
    assert (
        client.post("/api/v1/check-in", json=payload()).json()["decision"] == "release_unavailable"
    )
    with database.session() as db, db.begin():
        db.get(Deployment, deployment_id).control_state = "cancelled"
    assert (
        client.post("/api/v1/check-in", json=payload()).json()["decision"] == "assignment_cancelled"
    )
