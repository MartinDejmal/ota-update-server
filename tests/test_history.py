import base64
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, event

from app.db.models import (
    Attempt,
    CheckIn,
    Deployment,
    DownloadRequest,
    FirmwareObservation,
    Offer,
    OtaEvent,
)
from app.history import get_history
from app.security.admin_commands import create_admin


@pytest.fixture
def history(station):
    client, database, clock, device_id, release_id = station
    create_admin(database, "owner", "history-test-password")
    page = client.get("/admin/login")
    csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
    assert (
        client.post(
            "/admin/login",
            data={
                "username": "owner",
                "password": "history-test-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    return client, database, clock, device_id, release_id


def seed(history):
    _, database, clock, device_id, release_id = history
    now = clock[0]
    # Deliberately reuse an ID across tables to exercise the global tie breaker.
    identifier = str(uuid4())
    deployment_id = str(uuid4())
    source = {"build": 1, "sha256": "a" * 64}
    target = {"build": 2, "sha256": "b" * 64}
    with database.session() as db, db.begin():
        db.add(Deployment(id=deployment_id, device_id=device_id, release_id=release_id))
        db.flush()
        db.add(
            CheckIn(
                id=identifier,
                device_id=device_id,
                request_id=str(uuid4()),
                received_at=now,
                firmware=source,
                decision="offered",
                deployment_id=deployment_id,
                offer_id=identifier,
            )
        )
        db.flush()
        db.add(
            Offer(
                id=identifier,
                deployment_id=deployment_id,
                check_in_id=identifier,
                created_at=now,
                expires_at=now + timedelta(minutes=10),
                manifest=target,
                from_firmware=source,
            )
        )
        db.flush()
        db.add(
            Attempt(
                id=identifier,
                device_id=device_id,
                deployment_id=deployment_id,
                offer_id=identifier,
                body_digest="digest",
                from_firmware=source,
                to_firmware=target,
                started_at=now,
                status="confirmed",
                closed_at=now,
            )
        )
        db.flush()
        db.add_all(
            [
                FirmwareObservation(
                    id=identifier,
                    device_id=device_id,
                    check_in_id=identifier,
                    received_at=now,
                    previous_firmware=source,
                    firmware=target,
                ),
                DownloadRequest(
                    id=identifier,
                    attempt_id=identifier,
                    requested_at=now,
                    http_status=200,
                    bytes_sent=2,
                    finished_at=now,
                ),
                DownloadRequest(
                    attempt_id=identifier,
                    requested_at=now,
                    http_status=200,
                    bytes_sent=4,
                    finished_at=now,
                ),
                OtaEvent(
                    id=identifier,
                    attempt_id=identifier,
                    received_at=now,
                    occurred_at=now - timedelta(hours=5),
                    sequence=1,
                    body_digest="digest",
                    status="confirmed",
                    running_firmware=target,
                ),
            ]
        )
    return identifier, deployment_id


def endpoint(history):
    return f"/api/v1/admin/devices/{history[3]}/history"


def test_timeline_correlates_evidence_without_duplicate_confirmation(history):
    identifier, deployment_id = seed(history)
    response = history[0].get(endpoint(history))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    items = response.json()["items"]
    assert len(items) == 7
    assert len({item["id"] for item in items}) == 7
    assert {item["kind"] for item in items} == {
        "check_in",
        "offer",
        "firmware_observation",
        "attempt",
        "download",
        "ota_event",
    }
    assert sum(item["status"] == "confirmed" for item in items) == 1
    attempt = next(item for item in items if item["kind"] == "attempt")
    assert attempt["from_firmware"]["build"] == 1
    assert attempt["to_firmware"]["build"] == 2
    assert attempt["release_id"] == history[4]
    assert attempt["deployment_id"] == deployment_id
    downloads = [item for item in items if item["kind"] == "download"]
    assert sorted(item["bytes_sent"] for item in downloads) == [2, 4]
    assert all(item["attempt_id"] == identifier for item in downloads)
    ota = next(item for item in items if item["kind"] == "ota_event")
    assert ota["occurred_at"] < ota["server_time"]
    assert "digest" not in response.text and "token" not in response.text


def test_same_time_keyset_and_filters(history):
    _, deployment_id = seed(history)
    client = history[0]
    full = client.get(endpoint(history)).json()["items"]
    seen = []
    params = {"limit": 2}
    for _ in range(10):
        response = client.get(endpoint(history), params=params)
        assert response.status_code == 200
        page = response.json()
        assert len(page["items"]) <= 2
        seen.extend(page["items"])
        if not page["next_cursor"]:
            break
        params["cursor"] = page["next_cursor"]
    assert seen == full
    for filters in ({"release_id": history[4]}, {"deployment_id": deployment_id}):
        assert client.get(endpoint(history), params=filters).json()["items"] == full
    assert len(client.get(endpoint(history), params={"kind": "download"}).json()["items"]) == 2
    assert client.get(endpoint(history), params={"release_id": str(uuid4())}).json()["items"] == []
    for filters in (
        {"kind": "unknown"},
        {"cursor": "bad"},
        {"since": "2026-01-01"},
        {"limit": 101},
        {"since": "2026-12-15T00:00:00Z", "until": "2026-12-14T00:00:00Z"},
    ):
        assert client.get(endpoint(history), params=filters).status_code == 422


def test_utc_boundaries_dst_and_contact_retention(history):
    seed(history)
    _, database, clock, device_id, _ = history
    # Equivalent instants with different offsets remain inclusive.
    instant = clock[0].isoformat()
    offset = clock[0].astimezone(timezone(timedelta(hours=1))).isoformat()
    response = history[0].get(endpoint(history), params={"since": offset, "until": instant})
    assert len(response.json()["items"]) == 7
    assert (
        history[0]
        .get(
            endpoint(history),
            params={
                "since": (clock[0] + timedelta(microseconds=1)).isoformat(),
            },
        )
        .json()["items"]
        == []
    )
    with database.session() as db, db.begin():
        db.execute(delete(CheckIn).where(CheckIn.device_id == device_id))
    response = history[0].get(endpoint(history), params={"release_id": history[4]})
    items = response.json()["items"]
    assert len(items) == 6
    assert next(item for item in items if item["kind"] == "offer")["check_in_id"] is None
    assert (
        next(item for item in items if item["kind"] == "firmware_observation")["to_firmware"][
            "build"
        ]
        == 2
    )


def test_empty_unknown_and_session_required(history):
    client = history[0]
    assert client.get(endpoint(history)).json() == {"items": [], "next_cursor": None}
    assert client.get(f"/api/v1/admin/devices/{uuid4()}/history").status_code == 404
    client.cookies.clear()
    assert client.get(endpoint(history)).status_code == 401


def test_dst_repeated_local_hour_orders_by_utc(history):
    _, database, _, device_id, _ = history
    with database.session() as db, db.begin():
        for offset in ("+02:00", "+01:00"):
            db.add(
                CheckIn(
                    device_id=device_id,
                    request_id=str(uuid4()),
                    firmware={},
                    received_at=datetime.fromisoformat(f"2026-10-25T02:30:00{offset}"),
                    decision="no_assignment",
                )
            )
    html = history[0].get(f"/admin/devices/{device_id}?kind=check_in").text
    assert "02:30:00 CEST" in html and "02:30:00 CET" in html
    response = (
        history[0]
        .get(
            endpoint(history),
            params={
                "since": "2026-10-25T02:30:00+02:00",
                "until": "2026-10-25T02:30:00+01:00",
                "limit": 1,
            },
        )
        .json()
    )
    assert response["items"][0]["server_time"].startswith("2026-10-25T01:30:00")
    older = history[0].get(endpoint(history), params={"cursor": response["next_cursor"]}).json()
    assert older["items"][0]["server_time"].startswith("2026-10-25T00:30:00")


def test_late_rollback_retains_original_attempt_and_does_not_confirm_observation(history):
    identifier, deployment_id = seed(history)
    _, database, clock, _, _ = history
    with database.session() as db, db.begin():
        attempt = db.get(Attempt, identifier)
        attempt.status = "rolled_back"
        report = db.get(OtaEvent, identifier)
        report.status = "rolled_back"
        report.running_firmware = attempt.from_firmware
        report.error_code = "boot_failed"
        report.received_at = clock[0] + timedelta(days=3)
    result = history[0].get(endpoint(history)).json()
    report = result["items"][0]
    assert report["status"] == "rolled_back"
    assert report["deployment_id"] == deployment_id
    assert report["attempt_id"] == identifier
    assert report["error_code"] == "boot_failed"
    assert report["occurred_at"] < report["server_time"]
    observation = next(row for row in result["items"] if row["kind"] == "firmware_observation")
    assert observation["status"] == "observed"
    assert not any(row["status"] == "confirmed" for row in result["items"])
    page = history[0].get(f"/admin/devices/{history[3]}?kind=ota_event")
    assert "2 → 1" in page.text and "boot_failed" in page.text
    assert "Čas stanice" in page.text and "Návrat k původní verzi" in page.text


@pytest.mark.parametrize("identifier", [None, 42, [], {}])
def test_malformed_cursor_identifier_is_validation_error(history, identifier):
    cursor = base64.urlsafe_b64encode(
        json.dumps(
            [
                1,
                datetime.now(UTC).isoformat(),
                "check_in",
                identifier,
            ]
        ).encode()
    ).decode()
    assert history[0].get(endpoint(history), params={"cursor": cursor}).status_code == 422


def test_database_limits_before_hydration(history):
    seed(history)
    database = history[1]
    statements = []

    def capture(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        with database.session() as db:
            result = get_history(db, history[3], limit=1)
        assert len(result["items"]) == 1 and result["next_cursor"]
        union = next(statement for statement in statements if "UNION ALL" in statement)
        assert "LIMIT" in union and "ORDER BY" in union
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)
