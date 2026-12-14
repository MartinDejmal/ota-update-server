from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_checkin import assign, payload

from app.db.models import Attempt, CheckIn, Deployment, Device, OtaEvent, Release


def start(station):
    client, database, clock, device_id, release_id = station
    deployment_id = assign(database, device_id, release_id)
    offer = client.post("/api/v1/check-in", json=payload()).json()["ota"]
    attempt_id = str(uuid4())
    with database.session() as db, db.begin():
        db.add(
            Attempt(
                id=attempt_id,
                offer_id=offer["offer_id"],
                deployment_id=deployment_id,
                device_id=device_id,
                body_digest="test",
                from_firmware={"build": 1, "sha256": "a" * 64},
                to_firmware={"build": offer["build"], "sha256": offer["sha256"]},
                started_at=clock[0],
                last_activity_at=clock[0],
            )
        )
    return attempt_id, deployment_id


def event(attempt_id, status="confirmed", sequence=2, **changes):
    body = {
        "event_id": str(uuid4()),
        "attempt_id": attempt_id,
        "sequence": sequence,
        "status": status,
        "running_firmware": {"build": 2, "sha256": "b" * 64},
    }
    return body | changes


def post(client, *events):
    return client.post("/api/v1/ota-events", json={"events": events})


def test_shared_ingestion_replays_and_no_observation_regression(station):
    client, database, clock, device_id, _ = station
    attempt_id, deployment_id = start(station)
    body = payload() | {"firmware": {"build": 7, "sha256": "f" * 64}}
    assert client.post("/api/v1/check-in", json=body).status_code == 200
    confirmed = event(attempt_id, occurred_at="2026-01-01T00:00:00Z")
    clock[0] += timedelta(days=1)
    result = post(client, confirmed)
    assert result.status_code == 200
    assert result.json()["accepted_event_ids"] == [confirmed["event_id"]]
    replay = client.post(
        "/api/v1/check-in",
        json=payload() | {"firmware": {"build": 7, "sha256": "f" * 64}, "events": [confirmed]},
    )
    assert replay.status_code == 200
    assert replay.json()["accepted_event_ids"] == [confirmed["event_id"]]
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(OtaEvent)) == 1
        assert db.get(Deployment, deployment_id).control_state == "completed"
        stored = db.get(OtaEvent, confirmed["event_id"])
        assert stored.received_at == clock[0]
        assert stored.occurred_at < stored.received_at
        assert db.get(Device, device_id).observed_build == 7
    assert post(client, confirmed).status_code == 200
    assert post(client, confirmed | {"diagnostic": "changed"}).status_code == 409
    assert post(client, confirmed | {"event_id": str(uuid4())}).status_code == 409


def test_late_old_confirm_keeps_newer_confirmation_and_assignment(station):
    client, database, clock, device_id, release_id = station
    old_attempt, old_deployment = start(station)
    new_release_id = str(uuid4())
    with database.session() as db, db.begin():
        db.get(Deployment, old_deployment).control_state = "cancelled"
        db.get(Attempt, old_attempt).status = "unknown"
        old_release = db.get(Release, release_id)
        db.add(
            Release(
                id=new_release_id,
                build=3,
                version="3",
                artifact_sha256="c" * 64,
                size=4,
                storage_key="c" * 64 + ".bin",
                **{
                    key: getattr(old_release, key)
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
    (client.app.state.settings.firmware_dir / ("c" * 64 + ".bin")).write_bytes(b"new!")
    clock[0] += timedelta(hours=1)
    new_attempt, new_deployment = start(station[:-1] + (new_release_id,))
    newer = event(new_attempt, running_firmware={"build": 3, "sha256": "c" * 64})
    assert post(client, newer).status_code == 200
    clock[0] += timedelta(hours=1)
    assert post(client, event(old_attempt)).status_code == 200
    with database.session() as db:
        device = db.get(Device, device_id)
        assert device.last_confirmed_release_id == new_release_id
        assert device.last_confirmed_at == clock[0] - timedelta(hours=1)
        assert db.get(Deployment, old_deployment).control_state == "cancelled"
        assert db.get(Deployment, old_deployment).result_state == "confirmed"
        assert db.get(Deployment, new_deployment).control_state == "completed"


@pytest.mark.parametrize("via_checkin", [False, True])
def test_bad_event_rolls_back_whole_batch_and_contact(station, via_checkin):
    client, database, _, device_id, _ = station
    attempt_id, _ = start(station)
    good = event(attempt_id, "image_verified", 1)
    bad = event(attempt_id, running_firmware={"build": 2, "sha256": "c" * 64})
    result = (
        client.post("/api/v1/check-in", json=payload() | {"events": [good, bad]})
        if via_checkin
        else post(client, good, bad)
    )
    assert result.status_code == 409
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(OtaEvent)) == 0
        assert db.scalar(select(func.count()).select_from(CheckIn)) == 1
        assert db.get(Attempt, attempt_id).status == "started"
        assert db.get(Device, device_id).last_confirmed_release_id is None


def test_out_of_order_intermediate_and_conflicting_final(station):
    client, database, _, _, _ = station
    attempt_id, _ = start(station)
    assert post(client, event(attempt_id)).status_code == 200
    assert post(client, event(attempt_id, "image_verified", 1)).status_code == 200
    conflict = post(client, event(attempt_id, "failed", 3, error_code="self_test_failed"))
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "terminal_conflict"
    assert post(client, event(attempt_id, "image_verified", 4)).status_code == 409
    with database.session() as db:
        assert db.get(Attempt, attempt_id).status == "confirmed"
        assert db.scalar(select(func.count()).select_from(OtaEvent)) == 2


def test_late_confirm_after_cancellation_withdraw_and_unknown(station):
    client, database, clock, device_id, release_id = station
    attempt_id, deployment_id = start(station)
    with database.session() as db, db.begin():
        db.get(Deployment, deployment_id).control_state = "cancelled"
        db.get(Release, release_id).state = "withdrawn"
    clock[0] += timedelta(days=10)
    assert post(client, event(attempt_id, "image_verified", 1)).status_code == 200
    with database.session() as db:
        assert db.get(Attempt, attempt_id).status == "unknown"
    assert post(client, event(attempt_id)).status_code == 200
    with database.session() as db:
        deployment = db.get(Deployment, deployment_id)
        assert deployment.control_state == "cancelled"
        assert deployment.result_state == "confirmed"
        assert db.get(Device, device_id).last_confirmed_release_id == release_id


def test_foreign_attempt_is_404_and_batch_does_not_write(station):
    client, database, _, _, _ = station
    attempt_id, _ = start(station)
    with database.session() as db, db.begin():
        source = db.get(Device, db.get(Attempt, attempt_id).device_id)
        foreign = Device(
            name="other",
            product=source.product,
            hardware_revision=source.hardware_revision,
            chip=source.chip,
            ota_layout=source.ota_layout,
            signing_profile=source.signing_profile,
        )
        db.add(foreign)
        db.flush()
        db.get(Attempt, attempt_id).device_id = foreign.id
    assert post(client, event(attempt_id)).status_code == 404
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(OtaEvent)) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"sequence": 0},
        {"sequence": True},
        {"status": "started"},
        {"status": "failed"},
        {"sequence": 2**63},
    ],
)
def test_invalid_event_rejected(station, change):
    client, _, _, _, _ = station
    attempt_id, _ = start(station)
    assert post(client, event(attempt_id, **change)).status_code == 422


@pytest.mark.parametrize("status", ["confirmed", "rolled_back"])
def test_terminal_requires_matching_build_and_hash(station, status):
    client, _, _, _, _ = station
    attempt_id, _ = start(station)
    running = {"build": 9, "sha256": ("b" if status == "confirmed" else "a") * 64}
    assert post(client, event(attempt_id, status, running_firmware=running)).status_code == 409
    running["build"] = 2 if status == "confirmed" else 1
    assert post(client, event(attempt_id, status, running_firmware=running)).status_code == 200
