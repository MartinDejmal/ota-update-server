"""Simulated stations exercise approved MCP actions and the unchanged OTA API."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_checkin import payload
from test_events import event, post

from app.db.models import Attempt, Deployment, Device, MCPChange, Offer
from app.errors import APIError
from app.mcp_server.context import Principal
from app.mcp_server.reads import execute
from app.services import Actor, changes, write_transaction

PRINCIPAL = Principal(
    "lifecycle-agent",
    "test-client",
    frozenset(
        {
            "ota:devices:read",
            "ota:releases:read",
            "ota:deployments:read",
            "ota:history:read",
            "ota:deployments:create",
            "ota:deployments:cancel",
            "ota:deployments:retry",
        }
    ),
    None,
    None,
    issuer="https://issuer.test",
)


def propose(station, action, body, request_id=None):
    client, database, clock, _, _ = station
    with write_transaction(database) as db:
        change = changes.propose(
            db,
            PRINCIPAL,
            action,
            request_id or str(uuid4()),
            "Simulated station lifecycle",
            body,
            str(uuid4()),
            clock[0],
            settings=client.app.state.settings,
        )
        return change.id


def approve(station, change_id):
    client, database, clock, _, _ = station
    with write_transaction(database) as db:
        change = changes.decide(
            db,
            change_id,
            Actor("admin:test-approver"),
            True,
            None,
            clock[0],
            lambda row: changes.can_access(row, PRINCIPAL),
            settings=client.app.state.settings,
        )
        assert change.status == "applied", change.error_code
        return change.result_json


def read(station, name, arguments):
    return execute(name, arguments, PRINCIPAL, station[0].app.state)


def detail(station, deployment_id):
    return read(station, "ota_deployment_get", {"deployment_id": deployment_id})


def history(station, deployment_id):
    return read(
        station,
        "ota_device_history",
        {"device_id": station[3], "deployment_id": deployment_id, "limit": 50},
    )["items"]


def create(station):
    client, database, _, device_id, release_id = station
    assert client.post("/api/v1/check-in", json=payload()).status_code == 200
    change_id = propose(
        station, "deployment.create", {"device_id": device_id, "release_id": release_id}
    )
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Deployment)) == 0
    deployment_id = approve(station, change_id)["id"]
    assert detail(station, deployment_id)["result_state"] == "pending"
    return deployment_id


def start(station):
    deployment_id = create(station)
    client = station[0]
    contact = payload()
    response = client.post("/api/v1/check-in", json=contact)
    assert response.status_code == 200
    assert response.json()["decision"] == "offered"
    attempt_id = str(uuid4())
    response = client.post(
        "/api/v1/attempts",
        json={
            "attempt_id": attempt_id,
            "offer_id": response.json()["ota"]["offer_id"],
            "from_firmware": contact["firmware"],
        },
    )
    assert response.status_code == 201
    return deployment_id, attempt_id


def download(station, attempt_id):
    response = station[0].get(
        f"/api/v1/releases/{station[4]}/firmware", params={"attempt_id": attempt_id}
    )
    assert response.status_code == 200
    assert response.content == b"test"


def test_offline_assignment_waits_for_contact_and_cancel_prevents_offer(station):
    client, database, clock, device_id, release_id = station
    assert client.post("/api/v1/check-in", json=payload()).status_code == 200
    clock[0] += timedelta(days=2)
    change_id = propose(
        station, "deployment.create", {"device_id": device_id, "release_id": release_id}
    )
    deployment_id = approve(station, change_id)["id"]
    observed = detail(station, deployment_id)
    assert observed["control_state"] == "active"
    assert observed["result_state"] == "pending"
    assert observed["confirmed_at"] is None
    assert history(station, deployment_id) == []
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Offer)) == 0
        assert db.scalar(select(func.count()).select_from(Attempt)) == 0
    approve(station, propose(station, "deployment.cancel", {"deployment_id": deployment_id}))
    response = client.post("/api/v1/check-in", json=payload())
    assert response.status_code == 200 and response.json()["ota"] is None
    assert detail(station, deployment_id)["control_state"] == "cancelled"
    assert not any(item["kind"] in {"offer", "attempt"} for item in history(station, deployment_id))


@pytest.mark.parametrize("cancel_after_download", [False, True])
def test_download_and_image_verified_require_explicit_confirmation(station, cancel_after_download):
    client, database, _, device_id, release_id = station
    deployment_id, attempt_id = start(station)
    download(station, attempt_id)
    assert detail(station, deployment_id)["result_state"] == "started"
    if cancel_after_download:
        approve(station, propose(station, "deployment.cancel", {"deployment_id": deployment_id}))
        response = client.post("/api/v1/check-in", json=payload())
        assert response.status_code == 200 and response.json()["ota"] is None
    assert post(client, event(attempt_id, "image_verified", 1)).status_code == 200
    observed = detail(station, deployment_id)
    assert observed["result_state"] == "image_verified"
    assert observed["confirmed_at"] is None
    with database.session() as db:
        assert db.get(Device, device_id).last_confirmed_release_id is None
    assert post(client, event(attempt_id, "confirmed", 2)).status_code == 200
    observed = detail(station, deployment_id)
    assert observed["result_state"] == "confirmed"
    assert observed["confirmed_at"] is not None
    assert observed["control_state"] == ("cancelled" if cancel_after_download else "completed")
    with database.session() as db:
        assert db.get(Device, device_id).last_confirmed_release_id == release_id
    timeline = history(station, deployment_id)
    assert {item["kind"] for item in timeline} >= {"offer", "attempt", "download", "ota_event"}
    assert {item["status"] for item in timeline} >= {
        "download_requested",
        "image_verified",
        "confirmed",
    }
    assert all(item["deployment_id"] == deployment_id for item in timeline)


@pytest.mark.parametrize("status", ["failed", "rolled_back"])
def test_terminal_failure_is_preserved_in_reads_and_history(station, status):
    client, database, _, device_id, _ = station
    deployment_id, attempt_id = start(station)
    changeset = (
        {"error_code": "hash_mismatch"}
        if status == "failed"
        else {"running_firmware": {"build": 1, "sha256": "a" * 64}}
    )
    assert post(client, event(attempt_id, status, 1, **changeset)).status_code == 200
    observed = detail(station, deployment_id)
    assert observed["control_state"] == "active"
    assert observed["result_state"] == status
    assert observed["confirmed_at"] is None
    assert observed["retry_block"] == "release_blocked"
    assert any(
        item["kind"] == "ota_event" and item["status"] == status
        for item in history(station, deployment_id)
    )
    with database.session() as db:
        assert db.get(Device, device_id).last_confirmed_release_id is None


def test_unknown_is_read_only_until_checkin_and_retry_requires_approval(station):
    client, database, clock, _, _ = station
    deployment_id, attempt_id = start(station)
    with pytest.raises(APIError) as error:
        propose(
            station, "deployment.retry", {"deployment_id": deployment_id, "expected_generation": 0}
        )
    assert error.value.code == "attempt_active"
    clock[0] += timedelta(seconds=client.app.state.settings.attempt_idle_timeout_seconds)
    observed = detail(station, deployment_id)
    assert observed["timeout_due"]
    assert observed["result_state"] == "started"
    with database.session() as db:
        assert db.get(Attempt, attempt_id).status == "started"
    response = client.post("/api/v1/check-in", json=payload())
    assert response.status_code == 200 and response.json()["ota"] is None
    observed = detail(station, deployment_id)
    assert observed["result_state"] == "unknown"
    assert observed["retry_block"] == "attempt_result_unknown"
    request_id = str(uuid4())
    body = {"deployment_id": deployment_id, "expected_generation": 0}
    change_id = propose(station, "deployment.retry", body, request_id)
    assert detail(station, deployment_id)["retry_generation"] == 0
    assert approve(station, change_id)["retry_generation"] == 1
    assert propose(station, "deployment.retry", body, request_id) == change_id
    assert approve(station, change_id)["retry_generation"] == 1
    assert detail(station, deployment_id)["retry_generation"] == 1
    with database.session() as db:
        assert db.get(Attempt, attempt_id).status == "unknown"
        assert db.get(MCPChange, change_id).status == "applied"
        assert db.scalar(select(func.count()).select_from(Attempt)) == 1
    assert any(item["attempt_id"] == attempt_id for item in history(station, deployment_id))
    response = client.post("/api/v1/check-in", json=payload())
    assert response.status_code == 200 and response.json()["decision"] == "offered"
    next_attempt_id = str(uuid4())
    response = client.post(
        "/api/v1/attempts",
        json={
            "attempt_id": next_attempt_id,
            "offer_id": response.json()["ota"]["offer_id"],
            "from_firmware": payload()["firmware"],
        },
    )
    assert response.status_code == 201
    with database.session() as db:
        assert db.get(Attempt, next_attempt_id).retry_generation == 1
        assert db.get(Attempt, attempt_id).status == "unknown"
    assert {item["attempt_id"] for item in history(station, deployment_id)} >= {
        attempt_id,
        next_attempt_id,
    }
