"""MCP assignment eligibility, pilot prerequisites and read isolation."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.models import Base, Deployment, Device, Release
from app.errors import APIError
from app.services.deployment_check import check
from app.services.deployments import COMPATIBILITY


def assess(station):
    client, database, _, device_id, release_id = station
    with database.session() as db:
        return check(db, device_id, release_id, client.app.state.storage.firmware_dir)


def snapshot(database):
    with database.session() as db:
        return {
            table.name: list(db.execute(select(table)).all())
            for table in Base.metadata.sorted_tables
        }


@pytest.mark.parametrize(
    ("case", "reason", "web_reason"),
    [(field, "incompatible", "incompatible") for field in COMPATIBILITY]
    + [
        ("older_build", "incompatible", "incompatible"),
        ("same_build", "incompatible", "incompatible"),
        ("same_hash", "already_running", "already_running"),
        ("unknown_slot", "ota_slot_size_unknown", None),
        ("small_slot", "incompatible", "incompatible"),
        ("revoked", "credentials_inactive", None),
        ("missing_artifact", "release_unavailable", "release_unavailable"),
        ("withdrawn", "release_unavailable", "release_unavailable"),
        ("active", "active_deployment_exists", "active_deployment_exists"),
        ("allowed", None, None),
    ],
)
def test_assignment_table_is_pure(station, case, reason, web_reason):
    client, database, _, device_id, release_id = station
    with database.session() as db, db.begin():
        device, release = db.get(Device, device_id), db.get(Release, release_id)
        device.observed_build = 1
        device.observed_artifact_sha256 = "a" * 64
        device.ota_slot_size = 4
        if case in COMPATIBILITY:
            setattr(release, case, "other")
        elif case == "older_build":
            device.observed_build = 3
        elif case == "same_build":
            device.observed_build = 2
        elif case == "same_hash":
            device.observed_artifact_sha256 = release.artifact_sha256
        elif case == "unknown_slot":
            device.ota_slot_size = None
        elif case == "small_slot":
            device.ota_slot_size = 3
        elif case == "revoked":
            device.token_digest = None
        elif case == "withdrawn":
            release.state = "withdrawn"
        elif case == "active":
            db.add(Deployment(device_id=device_id, release_id=release_id))
    if case == "missing_artifact":
        (client.app.state.storage.firmware_dir / ("b" * 64 + ".bin")).unlink()
    before = snapshot(database)
    result = assess(station)
    assert result["allowed"] is (reason is None)
    assert result["reason"] == reason
    assert result["web_reason"] == web_reason
    assert result["credentials_active"] is (case != "revoked")
    assert result["device_id"] == device_id and result["release_id"] == release_id
    assert result["target_build"] == 2 and result["size"] == 4
    assert result["target_sha256"] == "b" * 64
    assert snapshot(database) == before


@pytest.mark.parametrize("missing", ["device", "release"])
def test_missing_objects(station, missing):
    client, database, _, device_id, release_id = station
    with database.session() as db, pytest.raises(APIError) as error:
        check(
            db,
            str(uuid4()) if missing == "device" else device_id,
            str(uuid4()) if missing == "release" else release_id,
            client.app.state.storage.firmware_dir,
        )
    assert error.value.code == "not_found"


def test_web_reason_takes_precedence_over_pilot_prerequisites(station):
    _, database, _, device_id, release_id = station
    with database.session() as db, db.begin():
        device = db.get(Device, device_id)
        device.token_digest = None
        device.ota_slot_size = None
        db.get(Release, release_id).state = "withdrawn"
    result = assess(station)
    assert result["reason"] == result["web_reason"] == "release_unavailable"
