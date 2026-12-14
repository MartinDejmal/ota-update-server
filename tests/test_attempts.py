from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_checkin import assign, payload

from app.db.models import Attempt, Deployment, Device, Offer, Release
from app.security.device import device_token_digest, new_device_token


def offer(client):
    contact = payload()
    result = client.post("/api/v1/check-in", json=contact)
    assert result.status_code == 200 and result.json()["decision"] == "offered"
    return {
        "attempt_id": str(uuid4()),
        "offer_id": result.json()["ota"]["offer_id"],
        "from_firmware": contact["firmware"],
    }


def test_start_replay_current_status_and_snapshots(station):
    client, database, clock, device_id, release_id = station
    deployment_id = assign(database, device_id, release_id)
    body = offer(client)
    first = client.post("/api/v1/attempts", json=body)
    assert first.status_code == 201 and first.json() == {
        "attempt_id": body["attempt_id"],
        "status": "started",
    }
    with database.session() as db:
        attempt = db.get(Attempt, body["attempt_id"])
        assert attempt.started_at == attempt.last_activity_at == clock[0]
        assert attempt.retry_generation == 0
        assert attempt.from_firmware == body["from_firmware"] | {"version": None}
        assert attempt.to_firmware == {"build": 2, "sha256": "b" * 64, "version": "2"}
        assert db.get(Deployment, deployment_id).result_state == "started"
    clock[0] += timedelta(minutes=10)
    replay = client.post("/api/v1/attempts", json=body)
    assert replay.status_code == 200 and replay.json() == first.json()
    with database.session() as db, db.begin():
        db.get(Attempt, body["attempt_id"]).status = "failed"
    assert client.post("/api/v1/attempts", json=body).json()["status"] == "failed"
    for changed in (
        body | {"offer_id": str(uuid4())},
        body | {"from_firmware": {"build": 1, "sha256": "c" * 64}},
    ):
        conflict = client.post("/api/v1/attempts", json=changed)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Attempt)) == 1


@pytest.mark.parametrize("elapsed, expected", [(599.999999, 201), (600, 409)])
def test_offer_ttl_boundary(station, elapsed, expected):
    client, database, clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = offer(client)
    clock[0] += timedelta(seconds=elapsed)
    assert client.post("/api/v1/attempts", json=body).status_code == expected


def test_concurrent_starts_keep_one_open(station):
    client, database, _clock, device_id, release_id = station
    assign(database, device_id, release_id)
    first = offer(client)
    second = first | {"attempt_id": str(uuid4())}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda body: client.post("/api/v1/attempts", json=body), (first, second))
        )
    assert sorted(result.status_code for result in results) == [201, 409]
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Attempt)) == 1


def test_concurrent_same_uuid_is_replay(station):
    client, database, _clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = offer(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post("/api/v1/attempts", json=body), range(2)))
    assert sorted(result.status_code for result in results) == [200, 201]
    assert results[0].json() == results[1].json()
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Attempt)) == 1


@pytest.mark.parametrize(
    "status, code, elapsed, expected",
    [
        ("failed", "network_timeout", 21599, 409),
        ("failed", "network_timeout", 21600, 201),
        ("failed", "hash_mismatch", 21600, 409),
        ("rolled_back", None, 21600, 409),
        ("unknown", None, 21600, 409),
    ],
)
def test_start_uses_shared_retry_policy(station, status, code, elapsed, expected):
    client, database, clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = offer(client)
    assert client.post("/api/v1/attempts", json=body).status_code == 201
    with database.session() as db, db.begin():
        attempt = db.get(Attempt, body["attempt_id"])
        attempt.status, attempt.error_code, attempt.closed_at = status, code, clock[0]
        # Isolate retry timing from the independently tested offer TTL.
        db.get(Offer, body["offer_id"]).expires_at = clock[0] + timedelta(days=1)
    clock[0] += timedelta(seconds=elapsed)
    result = client.post("/api/v1/attempts", json=body | {"attempt_id": str(uuid4())})
    assert result.status_code == expected


def test_foreign_offer_and_attempt_are_hidden(station):
    client, database, _clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = offer(client)
    assert client.post("/api/v1/attempts", json=body).status_code == 201
    token = new_device_token()
    with database.session() as db, db.begin():
        original = db.get(Device, device_id)
        db.add(
            Device(
                name="second",
                token_digest=device_token_digest(token),
                **{
                    key: getattr(original, key)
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
    headers = {"Authorization": f"Bearer {token}"}
    for foreign in (body, body | {"attempt_id": str(uuid4())}):
        assert client.post("/api/v1/attempts", json=foreign, headers=headers).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "observed",
        "cancelled",
        "withdrawn",
        "capacity",
        "compatibility",
        "generation",
        "battery",
        "missing_file",
    ],
)
def test_new_start_revalidates_offer(station, change):
    client, database, _clock, device_id, release_id = station
    deployment_id = assign(database, device_id, release_id)
    body = offer(client)
    with database.session() as db, db.begin():
        device = db.get(Device, device_id)
        deployment = db.get(Deployment, deployment_id)
        release = db.get(Release, release_id)
        if change == "source":
            body["from_firmware"]["sha256"] = "c" * 64
        elif change == "observed":
            device.observed_artifact_sha256 = "c" * 64
        elif change == "cancelled":
            deployment.control_state = "cancelled"
        elif change == "withdrawn":
            release.state = "withdrawn"
        elif change == "capacity":
            device.ota_slot_size = 1
        elif change == "compatibility":
            device.chip = "esp32c3"
        elif change == "generation":
            deployment.retry_generation += 1
        elif change == "battery":
            device.min_ota_battery_mv, device.battery_mv = 3000, 1000
        elif change == "missing_file":
            (client.app.state.settings.firmware_dir / release.storage_key).unlink()
    result = client.post("/api/v1/attempts", json=body)
    assert result.status_code == 409 and result.json()["error"]["code"] == "offer_not_startable"
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Attempt)) == 0


def test_idle_replay_persists_unknown_and_denial_keeps_timeout(station):
    client, database, clock, device_id, release_id = station
    assign(database, device_id, release_id)
    body = offer(client)
    assert client.post("/api/v1/attempts", json=body).status_code == 201
    clock[0] += timedelta(seconds=client.app.state.settings.attempt_idle_timeout_seconds)
    denied = client.post("/api/v1/attempts", json=body | {"attempt_id": str(uuid4())})
    assert denied.status_code == 409
    with database.session() as db:
        assert db.get(Attempt, body["attempt_id"]).status == "unknown"
    replay = client.post("/api/v1/attempts", json=body)
    assert replay.status_code == 200 and replay.json()["status"] == "unknown"
