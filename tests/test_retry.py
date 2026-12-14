"""Cross-route retry policy against SQLite and the real device/admin APIs."""

import re
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_checkin import assign, payload

from app.db.models import AdminAudit, Attempt, Deployment, Device, DownloadRequest
from app.security.admin_commands import create_admin


def contact(client):
    response = client.post("/api/v1/check-in", json=payload())
    assert response.status_code == 200, response.text
    return response.json()


def start(client, offer):
    body = {
        "attempt_id": str(uuid4()),
        "offer_id": offer["offer_id"],
        "from_firmware": payload()["firmware"],
    }
    result = client.post("/api/v1/attempts", json=body)
    assert result.status_code == 201, result.text
    return body


def event(client, body, status, code=None):
    running = payload()["firmware"]
    if status == "confirmed":
        running = {"build": 2, "sha256": "b" * 64}
    report = {
        "event_id": str(uuid4()),
        "attempt_id": body["attempt_id"],
        "sequence": 1 if status == "image_verified" else 2,
        "status": status,
        "running_firmware": running,
        "error_code": code,
    }
    response = client.post("/api/v1/ota-events", json={"events": [report]})
    assert response.status_code == 200, response.text
    assert response.json()["accepted_event_ids"] == [report["event_id"]]


def login(client, database):
    create_admin(database, "owner", "test-password")
    page = client.get("/admin/login")
    csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
    client.post(
        "/admin/login", data={"username": "owner", "password": "test-password", "csrf_token": csrf}
    )
    return {"X-CSRF-Token": client.cookies["__Host-ota_csrf"]}


def test_timeout_late_evidence_and_manual_retry(station):
    client, database, clock, device_id, release_id = station
    headers = login(client, database)
    url = "/api/v1/admin/deployments/" + assign(database, device_id, release_id)
    retry = url + "/retry"
    reason = {"reason": "Checked device over USB"}
    assert client.post(retry, headers=headers, json=reason).status_code == 409
    offer = contact(client)["ota"]
    body = start(client, offer)
    assert client.get(offer["url"], params={"attempt_id": body["attempt_id"]}).content == b"test"
    clock[0] += timedelta(seconds=1799)
    assert client.get(url).json()["retry_block"] == "attempt_active"
    assert client.post(retry, headers=headers, json=reason).status_code == 409
    clock[0] += timedelta(seconds=1)
    detail = client.get(url).json()
    assert detail["retry_block"] == "attempt_result_unknown"
    assert detail["result_state"] == "unknown"
    event(client, body, "image_verified")
    assert contact(client)["decision"] == "attempt_result_unknown"
    assert client.post("/api/v1/attempts", json=body).json()["status"] == "unknown"
    assert client.post(retry, json=reason).status_code == 403
    assert client.post(retry, headers=headers, json={"reason": " "}).status_code == 422
    assert client.post(retry, headers=headers, json=reason).json()["retry_generation"] == 1
    assert client.post(retry, headers=headers, json=reason).status_code == 409
    event(client, body, "rolled_back")
    assert client.get(url).json()["retry_block"] is None
    next_body = start(client, contact(client)["ota"])
    event(client, next_body, "confirmed")
    assert contact(client)["ota"] is None
    assert client.get(url).json()["control_state"] == "completed"
    assert client.post(retry, headers=headers, json=reason).status_code == 409
    with database.session() as db:
        audit = db.scalars(select(AdminAudit).where(AdminAudit.action == "deployment.retry")).one()
        assert audit.reason == reason["reason"]
        assert db.get(Attempt, body["attempt_id"]).status == "rolled_back"
        assert db.get(Device, device_id).last_confirmed_release_id == release_id
        assert db.scalars(select(DownloadRequest)).one().bytes_sent == 4


def test_transient_backoff_and_start_cap(station):
    client, database, clock, device_id, release_id = station
    url = "/api/v1/admin/deployments/" + assign(database, device_id, release_id)
    for i, code in enumerate(("network_timeout", "power_low", "flash_write_failed")):
        for _ in range(4):
            assert contact(client)["decision"] == "offered"
        body = start(client, contact(client)["ota"])
        event(client, body, "failed", code)
        if i == 0:
            login(client, database)
            detail = client.get(url).json()
            assert detail["retry_block"] == "retry_backoff"
            assert detail["next_retry_at"] == "2026-12-14T06:00:00Z"
        clock[0] += timedelta(seconds=21599)
        expected = "retry_backoff" if i < 2 else "release_blocked"
        assert contact(client)["decision"] == expected
        clock[0] += timedelta(seconds=1)
    assert contact(client)["decision"] == "release_blocked"
    with database.session() as db:
        assert len(db.scalars(select(Attempt)).all()) == 3


@pytest.mark.parametrize(
    "code", ["hash_mismatch", "signature_invalid", "self_test_failed", "incompatible"]
)
def test_hard_failure_invalidates_previous_offers_after_retry(station, code):
    client, database, _clock, device_id, release_id = station
    headers = login(client, database)
    url = "/api/v1/admin/deployments/" + assign(database, device_id, release_id)
    unused = contact(client)["ota"]
    body = start(client, contact(client)["ota"])
    event(client, body, "failed", code)
    assert contact(client)["decision"] == "release_blocked"
    assert (
        client.post(url + "/retry", headers=headers, json={"reason": "serviced"}).status_code == 200
    )
    stale = dict(body, attempt_id=str(uuid4()), offer_id=unused["offer_id"])
    assert client.post("/api/v1/attempts", json=stale).status_code == 409
    assert contact(client)["decision"] == "offered"


def test_maintenance_and_late_confirmation(station, monkeypatch):
    from app.cli import main

    client, database, clock, device_id, release_id = station
    deployment_id = assign(database, device_id, release_id)
    clock[0] -= timedelta(days=3650)
    body = start(client, contact(client)["ota"])
    monkeypatch.setenv("DATA_DIR", str(database.path.parent))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ota.test")
    monkeypatch.setattr("sys.argv", ["ota-server", "expire-attempts"])
    main()
    main()
    with database.session() as db:
        assert db.get(Deployment, deployment_id).result_state == "unknown"
    clock[0] += timedelta(days=3650)
    event(client, body, "confirmed")
    assert contact(client)["ota"] is None


def test_fourth_start_rejected_with_valid_offer_and_configured_limits(station):
    client, database, clock, device_id, release_id = station
    settings = client.app.state.settings
    settings.retry_backoff_seconds = 2
    assign(database, device_id, release_id)
    unused = contact(client)["ota"]
    for _ in range(3):
        body = start(client, contact(client)["ota"])
        clock[0] += timedelta(seconds=1)
        event(client, body, "failed", "power_low")
        clock[0] += timedelta(seconds=2)
    fourth = dict(body, attempt_id=str(uuid4()), offer_id=unused["offer_id"])
    response = client.post("/api/v1/attempts", json=fourth)
    assert response.status_code == 409
    with database.session() as db:
        assert db.get(Attempt, fourth["attempt_id"]) is None
