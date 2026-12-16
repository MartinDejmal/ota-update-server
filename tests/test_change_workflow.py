"""Atomic approval, durable replay and authorization regression tests."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Device, MCPChange
from app.errors import APIError
from app.mcp_server.context import Principal
from app.security.device import device_token_digest
from app.services import Actor, write_transaction
from app.services.changes import can_access, decide, effective_status, get_owned, propose

NOW = datetime(2026, 12, 16, tzinfo=UTC)
BODY = {
    "name": "station",
    "product": "meteo",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "prod",
}
PRINCIPAL = Principal(
    "subject",
    "client",
    frozenset({"ota:devices:read", "ota:devices:create", "ota:devices:revoke"}),
    None,
    None,
    issuer="https://issuer.test",
    expires_at=NOW + timedelta(hours=1),
)


@pytest.fixture
def database(tmp_path):
    db = Database(Settings(public_base_url="https://ota.test", data_dir=tmp_path))
    db.upgrade()
    yield db
    db.dispose()


def proposal(
    database, *, action="device.create", payload=None, principal=PRINCIPAL, request_id=None, now=NOW
):
    with write_transaction(database) as db:
        row = propose(
            db,
            principal,
            action,
            request_id or str(uuid4()),
            " reason ",
            payload or BODY,
            "trace",
            now,
        )
        return row.id


def approval(database, change_id, **kwargs):
    with write_transaction(database) as db:
        row = decide(
            db,
            change_id,
            Actor("admin"),
            kwargs.get("approve", True),
            kwargs.get("reason"),
            kwargs.get("now", NOW),
            kwargs.get("authorized", lambda _: True),
        )
        return row.status, row.error_code, row.result_json


def station(database):
    identifier = str(uuid4())
    with write_transaction(database) as db:
        db.add(
            Device(
                id=identifier, token_digest=device_token_digest("secret"), created_at=NOW, **BODY
            )
        )
    return identifier


def test_create_is_inactive_and_deduplicated_with_atomic_audit(database):
    request = str(uuid4())
    identifier = proposal(database, request_id=request)
    assert proposal(database, request_id=request) == identifier
    assert approval(database, identifier)[0] == "applied"
    status, _, result = approval(database, identifier)
    assert status == "applied" and result["credentials_active"] is False
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Device)) == 1
        device = db.get(Device, result["id"])
        assert device.token_digest is None
        audit = db.scalar(select(AdminAudit).where(AdminAudit.action == "device.create"))
        assert audit.actor == "admin" and audit.object_id == device.id
        assert audit.change_json["subject"] == "subject"
        assert audit.change_json["change_id"] == identifier
        assert audit.change_json["trace_id"] == "trace"
    with pytest.raises(APIError) as exc:
        proposal(database, request_id=request, payload={**BODY, "name": "changed"})
    assert exc.value.code == "idempotency_conflict"


def test_reused_key_conflicts_before_resolving_a_different_target(database):
    request = str(uuid4())
    proposal(database, request_id=request)
    with pytest.raises(APIError) as exc:
        proposal(
            database,
            action="device.revoke_token",
            request_id=request,
            payload={"device_id": str(uuid4())},
        )
    assert exc.value.code == "idempotency_conflict"


def test_caller_rollback_reverts_operation_and_terminal_transition(database):
    identifier = proposal(database)
    with pytest.raises(RuntimeError), write_transaction(database) as db:
        decide(db, identifier, Actor("admin"), True, None, NOW, lambda _: True)
        raise RuntimeError("rollback")
    with database.session() as db:
        assert db.get(MCPChange, identifier).status == "pending"
        assert db.scalar(select(func.count()).select_from(Device)) == 0
        assert db.scalar(select(func.count()).select_from(AdminAudit)) == 1
    assert approval(database, identifier)[0] == "applied"


def test_concurrent_double_approval_has_one_operation(database):
    identifier = proposal(database)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: approval(database, identifier), range(2)))
    assert results[0] == results[1]
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Device)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(AdminAudit)
                .where(AdminAudit.action == "device.create")
            )
            == 1
        )


@pytest.mark.parametrize("mutation", ["token", "product", "name", "deleted"])
def test_revoke_rejects_stale_device_state_durably(database, mutation):
    device_id = station(database)
    identifier = proposal(database, action="device.revoke_token", payload={"device_id": device_id})
    with write_transaction(database) as db:
        device = db.get(Device, device_id)
        if mutation == "deleted":
            db.delete(device)
        else:
            setattr(device, {"token": "token_digest"}.get(mutation, mutation), "changed")
    assert approval(database, identifier)[:2] == ("stale", "stale_change")
    with database.session() as db:
        assert db.get(MCPChange, identifier).status == "stale"
        if mutation == "token":
            assert db.get(Device, device_id).token_digest == "changed"


def test_revoke_success_and_safe_snapshot(database):
    device_id = station(database)
    identifier = proposal(database, action="device.revoke_token", payload={"device_id": device_id})
    with database.session() as db:
        row = db.get(MCPChange, identifier)
        assert row.payload_json["_snapshot"]["name"] == "station"
        assert "token" not in str(row.payload_json)
    assert approval(database, identifier)[0] == "applied"
    with database.session() as db:
        assert db.get(Device, device_id).token_digest is None


def test_scope_ownership_and_row_rights_rechecked_on_replay(database):
    request = str(uuid4())
    identifier = proposal(database, request_id=request)
    for principal in [
        replace(PRINCIPAL, scopes=frozenset()),
        replace(PRINCIPAL, products=frozenset({"other"})),
    ]:
        with pytest.raises(APIError):
            proposal(database, request_id=request, principal=principal)
        with database.session() as db, pytest.raises(APIError):
            get_owned(db, principal, identifier, NOW)
    for principal in [
        replace(PRINCIPAL, issuer="other"),
        replace(PRINCIPAL, client_id="other"),
        replace(PRINCIPAL, subject="other"),
    ]:
        with database.session() as db:
            assert not can_access(db.get(MCPChange, identifier), principal)
    # Product-scoped registration is allowed even with no existing allowed devices.
    proposal(
        database,
        principal=replace(PRINCIPAL, products=frozenset({"meteo"}), device_ids=frozenset()),
    )
    device_id = station(database)
    with pytest.raises(APIError) as exc:
        proposal(
            database,
            principal=replace(PRINCIPAL, device_ids=frozenset()),
            action="device.revoke_token",
            payload={"device_id": device_id},
        )
    assert exc.value.code == "not_found"


def test_expiry_policy_denial_and_rejection_are_durable(database):
    identifier = proposal(
        database, principal=replace(PRINCIPAL, expires_at=NOW + timedelta(seconds=1))
    )
    with database.session() as db:
        row = get_owned(db, PRINCIPAL, identifier, NOW + timedelta(seconds=1))
        assert effective_status(row, NOW + timedelta(seconds=1)) == "expired"
        assert row.status == "pending"
    assert approval(database, identifier, now=NOW + timedelta(seconds=1))[:2] == (
        "expired",
        "change_expired",
    )
    identifier = proposal(database)
    assert approval(database, identifier, authorized=lambda _: False)[:2] == (
        "stale",
        "stale_change",
    )
    identifier = proposal(database)
    assert approval(database, identifier, approve=False, reason=" Not now ")[0] == "rejected"
    with database.session() as db:
        audit = db.scalar(
            select(AdminAudit).where(
                AdminAudit.object_id == identifier, AdminAudit.action == "mcp.rejected"
            )
        )
        assert audit.reason == "Not now"


def test_retained_identity_authorizes_minimal_status_and_dedup(database):
    request = str(uuid4())
    identifier = proposal(database, request_id=request)
    approval(database, identifier)
    with write_transaction(database) as db:
        row = db.get(MCPChange, identifier)
        assert row is not None
        row.payload_json = row.result_json = row.reason = None
    assert proposal(database, request_id=request) == identifier
    with database.session() as db:
        assert get_owned(db, PRINCIPAL, identifier, NOW).status == "applied"


def test_pending_cap_expiry_and_input_validation(database):
    for _ in range(50):
        proposal(database)
    with pytest.raises(APIError) as exc:
        proposal(database)
    assert exc.value.code == "too_many_pending_changes"
    proposal(database, now=NOW + timedelta(minutes=11))
    with pytest.raises(APIError):
        proposal(database, payload={**BODY, "token": "secret"})
    with write_transaction(database) as db, pytest.raises(APIError):
        propose(db, PRINCIPAL, "device.create", str(uuid4()), " ", BODY, "trace", NOW)


def test_create_changed_payload_cannot_be_applied(database):
    identifier = proposal(database)
    with write_transaction(database) as db:
        row = db.get(MCPChange, identifier)
        assert row is not None
        row.payload_json = {**BODY, "name": "tampered"}
    assert approval(database, identifier)[:2] == ("stale", "stale_change")
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Device)) == 0


def test_replay_rechecks_current_revoke_product_and_token_expiry(database):
    device_id = station(database)
    request = str(uuid4())
    principal = replace(PRINCIPAL, products=frozenset({"meteo"}))
    identifier = proposal(
        database,
        action="device.revoke_token",
        principal=principal,
        payload={"device_id": device_id},
        request_id=request,
    )
    with write_transaction(database) as db:
        device = db.get(Device, device_id)
        assert device is not None
        device.product = "other"
    with pytest.raises(APIError) as exc:
        proposal(
            database,
            action="device.revoke_token",
            principal=principal,
            payload={"device_id": device_id},
            request_id=request,
        )
    assert exc.value.code == "not_found"
    with database.session() as db, pytest.raises(APIError):
        get_owned(db, principal, identifier, NOW)
    with pytest.raises(APIError):
        proposal(database, principal=replace(PRINCIPAL, expires_at=NOW))
