"""Approval snapshots, generation guards and durable deployment replay."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Attempt, Deployment, Device, Offer, Release
from app.errors import APIError
from app.mcp_server.context import Principal
from app.services import Actor, deployments, write_transaction
from app.services.changes import decide, get_owned, propose

NOW = datetime(2026, 12, 16, tzinfo=UTC)
COMPAT = {
    "product": "meteo",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "prod",
}
PRINCIPAL = Principal(
    "subject",
    "client",
    frozenset(
        {
            "ota:devices:read",
            "ota:releases:read",
            "ota:deployments:read",
            "ota:deployments:create",
            "ota:deployments:cancel",
            "ota:deployments:retry",
        }
    ),
    None,
    None,
    issuer="https://issuer.test",
    expires_at=NOW + timedelta(hours=1),
)


@pytest.fixture
def world(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    settings.firmware_dir.mkdir(exist_ok=True)
    (settings.firmware_dir / ("b" * 64 + ".bin")).write_bytes(b"data")
    device, release = str(uuid4()), str(uuid4())
    with write_transaction(database) as db:
        db.add(
            Device(
                id=device,
                name="station",
                token_digest="active",
                observed_build=1,
                observed_artifact_sha256="a" * 64,
                ota_slot_size=100,
                **COMPAT,
            )
        )
        db.add(
            Release(
                id=release,
                version="2",
                build=2,
                artifact_sha256="b" * 64,
                size=4,
                storage_key="b" * 64 + ".bin",
                **COMPAT,
            )
        )
    yield database, settings, device, release
    database.dispose()


def proposal(world, action="deployment.create", payload=None, principal=PRINCIPAL, request=None):
    database, settings, device, release = world
    with write_transaction(database) as db:
        return propose(
            db,
            principal,
            action,
            request or str(uuid4()),
            "Pilot",
            payload or {"device_id": device, "release_id": release},
            "trace",
            NOW,
            settings=settings,
        ).id


def approval(world, identifier, now=NOW, authorized=lambda _: True):
    database, settings, _, _ = world
    with write_transaction(database) as db:
        row = decide(db, identifier, Actor("admin"), True, None, now, authorized, settings=settings)
        return row.status, row.error_code, row.result_json


@pytest.mark.parametrize(
    "mutation", ["firmware", "withdraw", "credentials", "slot", "compatibility"]
)
def test_create_stale_is_durable(world, mutation):
    database, _, device, release = world
    identifier = proposal(world)
    with write_transaction(database) as db:
        row = db.get(Device, device)
        if mutation == "firmware":
            row.observed_build = 3
        elif mutation == "withdraw":
            db.get(Release, release).state = "withdrawn"
        elif mutation == "credentials":
            row.token_digest = None
        elif mutation == "slot":
            row.ota_slot_size = None
        else:
            row.chip = "other"
    assert approval(world, identifier)[:2] == ("stale", "stale_change")
    assert approval(world, identifier)[:2] == ("stale", "stale_change")
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Deployment)) == 0
        assert db.scalar(select(AdminAudit).where(AdminAudit.action == "mcp.stale"))


def test_contact_refresh_and_concurrent_approval_replay(world):
    database, _, device, _ = world
    request = str(uuid4())
    identifier = proposal(world, request=request)
    with write_transaction(database) as db:
        db.get(Device, device).last_seen_at = NOW + timedelta(seconds=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: approval(world, identifier), range(2)))
    assert results[0] == results[1]
    assert results[0][0] == "applied"
    assert proposal(world, request=request) == identifier
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Deployment)) == 1
        audit = db.scalar(select(AdminAudit).where(AdminAudit.action == "deployment.create"))
        assert audit.change_json["change_id"] == identifier
        assert audit.change_json["approver"] == "admin"


def test_competing_web_assignment_preserves_conflict(world):
    database, settings, device, release = world
    identifier = proposal(world)
    with write_transaction(database) as db:
        deployments.create_deployment(db, Actor("web"), device, release, settings.firmware_dir, NOW)
    assert approval(world, identifier)[:2] == ("stale", "active_deployment_exists")


def test_expiry_policy_and_access(world):
    identifier = proposal(world)
    assert approval(world, identifier, NOW + timedelta(minutes=10))[:2] == (
        "expired",
        "change_expired",
    )
    second = proposal(world)
    assert approval(world, second, authorized=lambda _: False)[:2] == ("stale", "stale_change")
    database = world[0]
    with database.session() as db:
        for principal in (
            replace(PRINCIPAL, subject="other"),
            replace(PRINCIPAL, device_ids=frozenset()),
            replace(PRINCIPAL, products=frozenset()),
            replace(PRINCIPAL, scopes=frozenset()),
        ):
            with pytest.raises(APIError):
                get_owned(db, principal, identifier, NOW)


def retry_world(world, status="unknown", age=0):
    deployment = approval(world, proposal(world))[2]["id"]
    offer = str(uuid4())
    with write_transaction(world[0]) as db:
        db.add(
            Offer(
                id=offer,
                deployment_id=deployment,
                expires_at=NOW + timedelta(minutes=10),
                manifest={},
            )
        )
        db.flush()
        db.add(
            Attempt(
                offer_id=offer,
                device_id=world[2],
                deployment_id=deployment,
                body_digest="a" * 64,
                from_firmware={},
                to_firmware={},
                status=status,
                started_at=NOW - timedelta(seconds=age),
                last_activity_at=NOW - timedelta(seconds=age),
                closed_at=NOW if status not in ("started", "image_verified") else None,
                error_code="network_timeout" if status == "failed" else None,
            )
        )
    return deployment


@pytest.mark.parametrize(
    "status,age", [("unknown", 0), ("failed", 0), ("rolled_back", 0), ("started", 2000)]
)
def test_retry_replay_and_timeout_projection(world, status, age):
    deployment = retry_world(world, status, age)
    request = str(uuid4())
    payload = {"deployment_id": deployment, "expected_generation": 0}
    identifier = proposal(world, "deployment.retry", payload, request=request)
    with world[0].session() as db:
        assert db.scalar(select(Attempt.status)) == status
    result = approval(world, identifier)
    assert result[0] == "applied" and result[2]["retry_generation"] == 1
    assert approval(world, identifier) == result
    assert proposal(world, "deployment.retry", payload, request=request) == identifier
    with world[0].session() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(AdminAudit)
                .where(AdminAudit.action == "deployment.retry")
            )
            == 1
        )


def test_retry_generation_and_active_attempt_guards(world):
    deployment = retry_world(world, "started")
    payload = {"deployment_id": deployment, "expected_generation": 0}
    with pytest.raises(APIError, match="attempt_active"):
        proposal(world, "deployment.retry", payload)
    with pytest.raises(APIError, match="stale_change"):
        proposal(world, "deployment.retry", {**payload, "expected_generation": 1})
    with write_transaction(world[0]) as db:
        db.scalar(select(Attempt)).status = "unknown"
    identifier = proposal(world, "deployment.retry", payload)
    with write_transaction(world[0]) as db:
        db.get(Deployment, deployment).retry_generation = 1
    assert approval(world, identifier)[:2] == ("stale", "stale_change")


def test_retry_not_required_and_cancel_terminal_state(world):
    deployment = approval(world, proposal(world))[2]["id"]
    with pytest.raises(APIError, match="retry_not_required"):
        proposal(world, "deployment.retry", {"deployment_id": deployment, "expected_generation": 0})
    identifier = proposal(world, "deployment.cancel", {"deployment_id": deployment})
    with write_transaction(world[0]) as db:
        db.get(Deployment, deployment).control_state = "completed"
    assert approval(world, identifier)[:2] == ("stale", "stale_change")


def test_expired_unrelated_attempt_does_not_require_fresh_retry(world):
    previous = retry_world(world, "started", 2000)
    with write_transaction(world[0]) as db:
        deployments.cancel_deployment(db, Actor("web"), previous, "replace", NOW)
    fresh = approval(world, proposal(world))[2]["id"]
    with pytest.raises(APIError, match="retry_not_required"):
        proposal(world, "deployment.retry", {"deployment_id": fresh, "expected_generation": 0})
    with world[0].session() as db:
        assert db.scalar(select(Attempt.status)) == "started"
        assert db.get(Deployment, fresh).retry_generation == 0


def test_attempt_started_after_retry_proposal_blocks_approval(world):
    deployment = retry_world(world)
    identifier = proposal(
        world, "deployment.retry", {"deployment_id": deployment, "expected_generation": 0}
    )
    with write_transaction(world[0]) as db:
        attempt = db.scalar(select(Attempt))
        attempt.status = "started"
        attempt.last_activity_at = NOW
    assert approval(world, identifier)[:2] == ("stale", "stale_change")
    with world[0].session() as db:
        assert db.get(Deployment, deployment).retry_generation == 0


@pytest.mark.parametrize("mutation", ["withdraw", "backoff_elapsed", "revoked"])
def test_retry_rechecks_current_eligibility_and_backoff(world, mutation):
    database, settings, device, release = world
    settings.retry_backoff_seconds = 30
    deployment = retry_world(world, "failed")
    identifier = proposal(
        world, "deployment.retry", {"deployment_id": deployment, "expected_generation": 0}
    )
    with write_transaction(database) as db:
        if mutation == "withdraw":
            db.get(Release, release).state = "withdrawn"
        elif mutation == "revoked":
            db.get(Device, device).token_digest = None
    when = NOW + timedelta(seconds=30 if mutation == "backoff_elapsed" else 1)
    assert approval(world, identifier, when)[:2] == ("stale", "stale_change")
    with database.session() as db:
        assert db.get(Deployment, deployment).retry_generation == 0
