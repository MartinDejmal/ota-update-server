"""Release approvals retain preconditions, authorization and atomic execution."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Deployment, MCPChange, Release
from app.errors import APIError
from app.mcp_server.context import Principal
from app.schemas import ReleaseMetadata
from app.services import Actor, write_transaction
from app.services.changes import can_access, decide, get_owned, propose
from app.services.history import get_history
from app.services.upload import PreparedRelease

NOW = datetime(2026, 12, 16, tzinfo=UTC)
METADATA = {
    "product": "meteo",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "prod",
    "build": 2,
    "version": "v2",
    "notes": "original",
}
PRINCIPAL = Principal(
    "subject",
    "client",
    frozenset(
        {"ota:releases:read", "ota:releases:import", "ota:releases:edit", "ota:releases:withdraw"}
    ),
    None,
    None,
    issuer="https://issuer.test",
    expires_at=NOW + timedelta(hours=1),
)


@pytest.fixture
def database(tmp_path):
    database = Database(Settings(public_base_url="https://ota.test", data_dir=tmp_path))
    database.upgrade()
    yield database
    database.dispose()


def insert_release(database):
    identifier = str(uuid4())
    with write_transaction(database) as db:
        db.add(
            Release(
                id=identifier,
                artifact_sha256="a" * 64,
                size=4,
                storage_key="a" * 64 + ".bin",
                created_at=NOW,
                **METADATA,
            )
        )
    return identifier


def import_payload():
    return {
        "artifact_id": str(uuid4()),
        "expected_sha256": "a" * 64,
        "expected_size": 4,
        "metadata": METADATA,
    }


def prepared(payload):
    return PreparedRelease(
        ReleaseMetadata.model_validate(payload["metadata"]),
        payload["expected_sha256"],
        payload["expected_size"],
        payload["expected_sha256"] + ".bin",
        {},
    )


def proposal(database, action, payload, principal=PRINCIPAL, request_id=None):
    with write_transaction(database) as db:
        return propose(
            db, principal, action, request_id or str(uuid4()), "reason", payload, "trace", NOW
        ).id


def approve(database, identifier, **kwargs):
    with write_transaction(database) as db:
        row = decide(db, identifier, Actor("admin"), True, None, NOW, lambda _: True, **kwargs)
        return row.status, row.error_code, row.result_json


def test_notes_snapshot_stale_and_safe_domain_audit(database):
    release_id = insert_release(database)
    first = proposal(database, "release.set_notes", {"release_id": release_id, "notes": "first"})
    second = proposal(database, "release.set_notes", {"release_id": release_id, "notes": "second"})
    with database.session() as db:
        impact = db.get(MCPChange, first).payload_json["_snapshot"]
        assert "active_deployment_ids" not in impact and "notes" not in impact
    assert approve(database, first)[0] == "applied"
    assert approve(database, second)[:2] == ("stale", "stale_change")
    with database.session() as db:
        assert db.get(Release, release_id).notes == "first"
        audit = db.scalar(select(AdminAudit).where(AdminAudit.action == "release.notes"))
        assert audit.change_json["change_id"] == first
        assert audit.change_json["request_id"] and audit.change_json["trace_id"] == "trace"
        assert audit.change_json["approver"] == audit.actor == "admin"
        assert "first" not in str(audit.change_json)


@pytest.mark.parametrize(
    "field,value",
    [("sha256", "b" * 64), ("size", 5), ("metadata", ReleaseMetadata(**{**METADATA, "build": 3}))],
)
def test_import_mismatched_preparation_is_durable(database, field, value):
    payload = import_payload()
    identifier = proposal(database, "release.import", payload)
    assert approve(database, identifier, prepared=replace(prepared(payload), **{field: value}))[
        :2
    ] == ("failed", "artifact_mismatch")
    assert approve(database, identifier, prepared=prepared(payload))[:2] == (
        "failed",
        "artifact_mismatch",
    )
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 0


def test_import_replay_race_and_atomic_registration_audit(database):
    payload, request_id = import_payload(), str(uuid4())
    identifier = proposal(database, "release.import", payload, request_id=request_id)
    assert proposal(database, "release.import", payload, request_id=request_id) == identifier
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(lambda _: approve(database, identifier, prepared=prepared(payload)), range(2))
        )
    assert outcomes[0] == outcomes[1] and outcomes[0][0] == "applied"
    assert proposal(database, "release.import", payload, request_id=request_id) == identifier
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 1
        audits = list(db.scalars(select(AdminAudit).where(AdminAudit.action == "release.create")))
        assert len(audits) == 1 and audits[0].change_json["change_id"] == identifier
        assert db.scalar(select(func.count()).select_from(Deployment)) == 0


def test_import_duplicate_and_preparation_failure_never_register(database):
    payload = import_payload()
    identifier = proposal(database, "release.import", payload)
    insert_release(database)
    assert approve(database, identifier, prepared=prepared(payload))[:2] == (
        "failed",
        "release_exists",
    )
    with pytest.raises(APIError) as exc:
        proposal(database, "release.import", payload)
    assert exc.value.code == "release_exists"
    payload = {**payload, "metadata": {**METADATA, "build": 3}}
    identifier = proposal(database, "release.import", payload)
    assert approve(database, identifier, preparation_error="artifact_mismatch")[:2] == (
        "failed",
        "artifact_mismatch",
    )
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(AdminAudit)
                .where(AdminAudit.action == "release.create")
            )
            == 0
        )


def test_prepared_import_rechecks_expiry_policy_and_payload(database):
    payload = import_payload()
    identifier = proposal(database, "release.import", payload)
    with write_transaction(database) as db:
        row = db.get(MCPChange, identifier)
        row.payload_json = {**row.payload_json, "expected_size": 9}
    assert approve(database, identifier, prepared=prepared(payload))[:2] == (
        "stale",
        "stale_change",
    )
    identifier = proposal(database, "release.import", payload)
    with write_transaction(database) as db:
        row = decide(
            db,
            identifier,
            Actor("admin"),
            True,
            None,
            NOW + timedelta(minutes=10),
            lambda _: True,
            prepared=prepared(payload),
        )
        assert (row.status, row.error_code) == ("expired", "change_expired")
    identifier = proposal(database, "release.import", payload)
    with write_transaction(database) as db:
        row = decide(
            db,
            identifier,
            Actor("admin"),
            True,
            None,
            NOW,
            lambda _: False,
            prepared=prepared(payload),
        )
        assert (row.status, row.error_code) == ("stale", "stale_change")
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 0


def test_release_access_scopes_product_ownership_and_full_withdraw(database):
    release_id = insert_release(database)
    payload = {"release_id": release_id, "notes": "next"}
    principal = replace(PRINCIPAL, products=frozenset({"meteo"}), device_ids=frozenset())
    identifier = proposal(database, "release.set_notes", payload, principal)
    for denied in [
        replace(principal, products=frozenset({"other"})),
        replace(principal, scopes=frozenset()),
        replace(principal, subject="other"),
    ]:
        with database.session() as db:
            assert not can_access(db.get(MCPChange, identifier), denied)
            with pytest.raises(APIError) as exc:
                get_owned(db, denied, identifier, NOW)
            assert exc.value.code == "not_found"
    for scoped in [
        principal,
        replace(PRINCIPAL, products=frozenset({"meteo"})),
        replace(PRINCIPAL, device_ids=frozenset()),
    ]:
        with pytest.raises(APIError) as exc:
            proposal(database, "release.withdraw", {"release_id": release_id}, scoped)
        assert exc.value.code == "forbidden"
    with write_transaction(database) as db:
        db.get(Release, release_id).product = "other"
    with database.session() as db, pytest.raises(APIError):
        get_owned(db, principal, identifier, NOW)


def test_withdraw_changed_assignments_stales_and_preserves_history(station):
    client, database, _clock, device_id, release_id = station
    identifier = proposal(database, "release.withdraw", {"release_id": release_id})
    deployment_id = str(uuid4())
    with write_transaction(database) as db:
        db.add(Deployment(id=deployment_id, device_id=device_id, release_id=release_id))
    assert approve(database, identifier)[:2] == ("stale", "stale_change")
    check_in = {
        "request_id": str(uuid4()),
        "firmware": {"build": 1, "sha256": "a" * 64},
        "ota_slot_size": 4096,
        "events": [],
    }
    offer = client.post("/api/v1/check-in", json=check_in).json()["ota"]
    attempt_id = str(uuid4())
    started = client.post(
        "/api/v1/attempts",
        json={
            "attempt_id": attempt_id,
            "offer_id": offer["offer_id"],
            "from_firmware": check_in["firmware"],
        },
    )
    assert started.status_code == 201
    with database.session() as db:
        before_history = get_history(db, device_id)["items"]
    identifier = proposal(database, "release.withdraw", {"release_id": release_id})
    with database.session() as db:
        impact = db.get(MCPChange, identifier).payload_json["_snapshot"]
        assert impact["active_deployment_ids"] == [deployment_id]
        assert impact["active_deployment_count"] == 1
    assert approve(database, identifier)[0] == "applied"
    denied = client.get(
        f"/api/v1/releases/{release_id}/firmware", params={"attempt_id": attempt_id}
    )
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "not_found"
    with database.session() as db:
        assert get_history(db, device_id)["items"] == before_history
    response = client.post(
        "/api/v1/check-in",
        json={
            "request_id": str(uuid4()),
            "firmware": {"build": 1, "sha256": "a" * 64},
            "ota_slot_size": 4096,
            "events": [],
        },
    )
    assert response.status_code == 200 and response.json()["decision"] == "release_unavailable"
    with database.session() as db:
        assert db.get(Deployment, deployment_id).control_state == "active"
        assert db.get(Release, release_id).state == "withdrawn"


def test_distinct_import_proposals_racing_for_build_register_once(database):
    payload = import_payload()
    identifiers = [proposal(database, "release.import", payload) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda identifier: approve(database, identifier, prepared=prepared(payload)),
                identifiers,
            )
        )
    assert sorted(result[0] for result in outcomes) == ["applied", "failed"]
    assert [result[1] for result in outcomes if result[0] == "failed"] == ["release_exists"]
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Release)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(AdminAudit)
                .where(AdminAudit.action == "release.create")
            )
            == 1
        )


def test_same_notes_noop_and_already_withdrawn_conflict(database):
    release_id = insert_release(database)
    identifier = proposal(
        database, "release.set_notes", {"release_id": release_id, "notes": METADATA["notes"]}
    )
    assert approve(database, identifier)[2] == {"id": release_id, "notes_changed": False}
    identifier = proposal(database, "release.withdraw", {"release_id": release_id})
    assert approve(database, identifier)[0] == "applied"
    with pytest.raises(APIError) as exc:
        proposal(database, "release.withdraw", {"release_id": release_id})
    assert exc.value.code == "release_unavailable"
    with database.session() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(AdminAudit)
                .where(AdminAudit.action == "release.notes")
            )
            == 0
        )


def test_import_rollback_leaves_no_registration_or_terminal_result(database):
    payload = import_payload()
    identifier = proposal(database, "release.import", payload)
    with pytest.raises(RuntimeError), write_transaction(database) as db:
        decide(
            db,
            identifier,
            Actor("admin"),
            True,
            None,
            NOW,
            lambda _: True,
            prepared=prepared(payload),
        )
        raise RuntimeError("rollback")
    with database.session() as db:
        assert db.get(MCPChange, identifier).status == "pending"
        assert db.scalar(select(func.count()).select_from(Release)) == 0
