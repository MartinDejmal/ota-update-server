"""MCP read contracts, isolation and read-only evidence."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.models import Attempt, Base, CheckIn, Deployment, Device, Offer, OtaEvent, Release
from app.errors import APIError
from app.mcp_server.context import Principal
from app.mcp_server.reads import TOOLS, execute

FULL = Principal("test-subject", "test-client", frozenset(), None, None)


def call(station, name, args=None, principal=FULL):
    return execute(name, args or {}, principal, station[0].app.state)


def snapshot(database):
    with database.session() as db:
        return {
            table.name: list(db.execute(select(table)).all())
            for table in Base.metadata.sorted_tables
        }


def test_catalog_and_strict_inputs(station):
    _, _, _, device_id, release_id = station
    assert len(TOOLS) == 9
    assert call(station, "ota_device_get", {"device_id": device_id})["credentials_active"]
    release = call(station, "ota_release_get", {"release_id": release_id})
    assert release["availability"] == "available"
    assert "storage_key" not in release
    for args in ({"limit": 0}, {"limit": 51}, {"limit": "2"}, {"unknown": True}):
        with pytest.raises(ValidationError):
            call(station, "ota_devices_list", args)
    with pytest.raises(ValidationError):
        call(station, "ota_device_get", {"device_id": "invalid"})
    with pytest.raises(ValidationError):
        call(
            station, "ota_device_history", {"device_id": device_id, "since": "2026-01-01T00:00:00"}
        )


def test_cursor_order_tampering_and_identity(station):
    _, database, clock, device_id, _ = station
    with database.session() as db, db.begin():
        original = db.get(Device, device_id)
        original.created_at = clock[0]
        for number in range(5):
            db.add(
                Device(
                    name=f"station {number}",
                    created_at=clock[0],
                    product="meteo",
                    hardware_revision="v1",
                    chip="esp32",
                    ota_layout="ab",
                    signing_profile="prod",
                )
            )
    seen = []
    cursor = None
    while True:
        page = call(
            station, "ota_devices_list", {"limit": 2, **({"cursor": cursor} if cursor else {})}
        )
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 6
    page = call(station, "ota_devices_list", {"limit": 1})
    cursor = page["next_cursor"]
    for token, principal, extra in (
        ("X" + cursor[1:], FULL, {}),
        (cursor + "=", FULL, {}),
        (cursor, replace(FULL, subject="other"), {}),
        (cursor, replace(FULL, device_ids=frozenset({device_id})), {}),
        (cursor, FULL, {"product": "meteo"}),
    ):
        with pytest.raises(APIError) as error:
            call(station, "ota_devices_list", {"cursor": token, **extra}, principal)
        assert error.value.code == "invalid_cursor"


def test_sql_visibility_and_cross_links(station):
    _, database, clock, device_id, release_id = station
    hidden_release_id, hidden_device_id, deployment_id = (str(uuid4()) for _ in range(3))
    with database.session() as db, db.begin():
        db.add(
            Release(
                id=hidden_release_id,
                product="hidden",
                hardware_revision="v1",
                chip="esp32",
                ota_layout="ab",
                signing_profile="prod",
                build=3,
                version="private",
                artifact_sha256="c" * 64,
                storage_key="c" * 64 + ".bin",
                size=4,
            )
        )
        db.add(
            Device(
                id=hidden_device_id,
                name="private",
                product="hidden",
                hardware_revision="v1",
                chip="esp32",
                ota_layout="ab",
                signing_profile="prod",
                created_at=clock[0] + timedelta(days=1),
            )
        )
        db.flush()
        db.get(Device, device_id).last_confirmed_release_id = hidden_release_id
        db.add(Deployment(id=deployment_id, device_id=device_id, release_id=hidden_release_id))
        db.flush()
        db.add(
            CheckIn(
                device_id=device_id,
                request_id=str(uuid4()),
                firmware={"build": 1, "sha256": "a" * 64},
                decision="no_update",
                deployment_id=deployment_id,
            )
        )
    principal = replace(FULL, products=frozenset({"meteo"}), device_ids=frozenset({device_id}))
    assert [
        item["id"] for item in call(station, "ota_devices_list", {"limit": 1}, principal)["items"]
    ] == [device_id]
    assert (
        call(station, "ota_device_get", {"device_id": device_id}, principal)[
            "last_confirmed_firmware"
        ]
        is None
    )
    assert call(station, "ota_deployments_list", {}, principal)["items"] == []
    assert call(station, "ota_device_history", {"device_id": device_id}, principal)["items"] == []
    for name, args in (
        ("ota_device_get", {"device_id": hidden_device_id}),
        ("ota_release_get", {"release_id": hidden_release_id}),
        ("ota_deployment_check", {"device_id": hidden_device_id, "release_id": release_id}),
        ("ota_deployment_check", {"device_id": device_id, "release_id": hidden_release_id}),
        ("ota_deployment_get", {"deployment_id": deployment_id}),
        ("ota_device_history", {"device_id": device_id, "release_id": hidden_release_id}),
    ):
        with pytest.raises(APIError) as error:
            call(station, name, args, principal)
        assert error.value.code == "not_found"
    with pytest.raises(APIError):
        call(station, "ota_overview", {}, principal)
    assert (
        call(station, "ota_release_get", {"release_id": release_id}, principal)["id"] == release_id
    )


def test_expired_attempt_reads_never_write(station):
    _, database, clock, device_id, release_id = station
    with database.session() as db, db.begin():
        deployment = Deployment(device_id=device_id, release_id=release_id)
        db.add(deployment)
        db.flush()
        offer = Offer(
            deployment_id=deployment.id,
            expires_at=clock[0],
            manifest={"build": 2, "version": "2", "sha256": "b" * 64},
        )
        db.add(offer)
        db.flush()
        db.add(
            Attempt(
                device_id=device_id,
                deployment_id=deployment.id,
                offer_id=offer.id,
                body_digest="d" * 64,
                from_firmware={"build": 1},
                to_firmware={"build": 2},
                started_at=clock[0] - timedelta(days=1),
                last_activity_at=clock[0] - timedelta(days=1),
            )
        )
        db.flush()
        attempt = db.scalar(select(Attempt).where(Attempt.deployment_id == deployment.id))
        db.add(
            CheckIn(
                device_id=device_id,
                request_id=str(uuid4()),
                received_at=clock[0],
                firmware={"build": 1, "sha256": "a" * 64},
                decision="update_available",
                deployment_id=deployment.id,
                offer_id=offer.id,
            )
        )
        db.add(
            OtaEvent(
                attempt_id=attempt.id,
                sequence=1,
                body_digest="e" * 64,
                status="image_verified",
                running_firmware={"build": 2, "sha256": "b" * 64},
                diagnostic="SECRET_DIAGNOSTIC",
                error_code=None,
            )
        )
        deployment_id = deployment.id
    before = snapshot(database)
    detail = call(station, "ota_deployment_get", {"deployment_id": deployment_id})
    assert detail["timeout_due"] is True
    assert detail["retry_block"] == "attempt_active"
    for name, args in (
        ("ota_deployment_check", {"device_id": device_id, "release_id": release_id}),
        ("ota_overview", {}),
        ("ota_devices_list", {}),
        ("ota_releases_list", {}),
        ("ota_deployments_list", {}),
        ("ota_device_history", {"device_id": device_id}),
    ):
        call(station, name, args)
    timeline = call(station, "ota_device_history", {"device_id": device_id})
    assert {item["kind"] for item in timeline["items"]} == {
        "attempt",
        "offer",
        "check_in",
        "ota_event",
    }
    assert all(
        item["deployment_id"] == deployment_id and item["release_id"] == release_id
        for item in timeline["items"]
    )
    assert "SECRET_DIAGNOSTIC" not in json.dumps(timeline)
    assert snapshot(database) == before


def test_history_pagination_and_redaction(station):
    _, database, clock, device_id, _ = station
    with database.session() as db, db.begin():
        for number in range(6):
            db.add(
                CheckIn(
                    device_id=device_id,
                    request_id=str(uuid4()),
                    received_at=clock[0],
                    firmware={"build": 1, "sha256": "a" * 64},
                    decision="no_update",
                    reset_reason="SECRET_NETWORK",
                    rssi=-50,
                )
            )
    identifiers = []
    cursor = None
    while True:
        page = call(
            station,
            "ota_device_history",
            {"device_id": device_id, "limit": 2, **({"cursor": cursor} if cursor else {})},
        )
        identifiers.extend(item["source_id"] for item in page["items"])
        serialized = json.dumps(page)
        assert (
            "SECRET_NETWORK" not in serialized
            and "rssi" not in serialized
            and "request_id" not in serialized
        )
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(set(identifiers)) == len(identifiers) == 6


def test_byte_pages_keep_every_row_and_long_notes_are_bounded(station):
    _, database, clock, _device_id, release_id = station
    with database.session() as db, db.begin():
        db.get(Release, release_id).notes = "\U0001f600" * 4096
        for number in range(49):
            db.add(
                Device(
                    name="\U0001f600" * 128,
                    created_at=clock[0],
                    product="meteo",
                    hardware_revision="v1",
                    chip="esp32",
                    ota_layout="ab",
                    signing_profile="prod",
                )
            )
    seen = []
    cursor = None
    page_sizes = []
    while True:
        page = call(
            station, "ota_devices_list", {"limit": 50, **({"cursor": cursor} if cursor else {})}
        )
        assert len(json.dumps(page, separators=(",", ":")).encode()) <= 40 * 1024
        page_sizes.append(len(page["items"]))
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(set(seen)) == len(seen) == 50
    assert len(page_sizes) > 1
    detail = call(station, "ota_release_get", {"release_id": release_id})
    assert len(json.dumps(detail, separators=(",", ":")).encode()) <= 40 * 1024
    assert detail["notes"]
    assert detail["notes_truncated"] is True
