import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_downloads import get_firmware
from test_downloads import transfers as transfers  # noqa: PLC0414

from app.db.models import (
    AdminAudit,
    Attempt,
    CheckIn,
    Deployment,
    DownloadRequest,
    FirmwareObservation,
    MaintenanceLease,
    Offer,
    OtaEvent,
    Release,
    RequestDedup,
)
from app.firmware.catalog import release_availability, release_response
from app.firmware.staging import staging_lock
from app.maintenance import Lease, MaintenanceBusy, run_audit, run_maintenance


def test_lease_excludes_second_worker_and_recovers_expired_owner(station, monkeypatch):
    client, database, clock, _, _ = station
    monkeypatch.setattr("app.maintenance.utc_now", lambda: clock[0])
    first, second = Lease(database), Lease(database)
    first.acquire()
    with pytest.raises(MaintenanceBusy):
        run_maintenance(client.app.state.settings)
    with database.session() as db, db.begin():
        db.get(MaintenanceLease, "maintenance").expires_at = clock[0] - timedelta(days=1)
    second.acquire()
    with pytest.raises(MaintenanceBusy), first.batch():
        pass
    first.release()
    with database.session() as db:
        assert db.get(MaintenanceLease, "maintenance").owner == second.owner
    second.release()


def test_short_contact_retention_preserves_replay_and_all_evidence(station, monkeypatch):
    client, database, clock, device_id, release_id = station
    settings = client.app.state.settings.model_copy(update={"checkin_retention_days": 1})
    now = clock[0]
    monkeypatch.setattr("app.maintenance.utc_now", lambda: now)
    old = now - timedelta(days=100)
    identifiers = {
        key: str(uuid4()) for key in ("contact", "unused", "deployment", "offer", "attempt")
    }
    request_id = str(uuid4())
    with database.session() as db, db.begin():
        db.add(Deployment(id=identifiers["deployment"], device_id=device_id, release_id=release_id))
        db.flush()
        db.add(
            CheckIn(
                id=identifiers["contact"],
                device_id=device_id,
                request_id=request_id,
                firmware={},
                decision="offered",
                received_at=old,
                offer_id=identifiers["offer"],
            )
        )
        db.flush()
        db.add_all(
            [
                Offer(
                    id=identifiers["offer"],
                    deployment_id=identifiers["deployment"],
                    check_in_id=identifiers["contact"],
                    expires_at=old,
                    manifest={},
                ),
                Offer(
                    id=identifiers["unused"],
                    deployment_id=identifiers["deployment"],
                    expires_at=old,
                    manifest={},
                ),
                FirmwareObservation(
                    device_id=device_id,
                    check_in_id=identifiers["contact"],
                    previous_firmware={},
                    firmware={},
                ),
                RequestDedup(
                    device_id=device_id,
                    request_id=request_id,
                    body_digest="digest",
                    response={"replay": True},
                    created_at=now - timedelta(days=2),
                    expires_at=now + timedelta(days=5),
                ),
                RequestDedup(
                    device_id=device_id,
                    request_id=str(uuid4()),
                    body_digest="digest",
                    response={},
                    created_at=old,
                    expires_at=now - timedelta(days=1),
                ),
                AdminAudit(actor="owner", action="test", object_type="device", object_id=device_id),
            ]
        )
        db.flush()
        db.add(
            Attempt(
                id=identifiers["attempt"],
                device_id=device_id,
                deployment_id=identifiers["deployment"],
                offer_id=identifiers["offer"],
                body_digest="digest",
                from_firmware={},
                to_firmware={},
                started_at=old,
                last_activity_at=old,
            )
        )
        db.flush()
        db.add_all(
            [
                DownloadRequest(attempt_id=identifiers["attempt"], bytes_sent=0),
                OtaEvent(
                    attempt_id=identifiers["attempt"],
                    sequence=1,
                    body_digest="digest",
                    status="started",
                    running_firmware={},
                ),
            ]
        )
    report = run_maintenance(settings)
    assert report["deleted_check_ins"] == 1
    assert report["deleted_request_dedup"] == 1
    assert report["deleted_offers"] == 1
    assert report["expired_attempts"] == 1
    with database.session() as db:
        assert db.get(CheckIn, identifiers["contact"]) is None
        assert db.get(Offer, identifiers["offer"]).check_in_id is None
        assert db.get(Attempt, identifiers["attempt"]).status == "unknown"
        assert db.get(RequestDedup, (device_id, request_id)).response == {"replay": True}
        for model in (FirmwareObservation, OtaEvent, DownloadRequest, AdminAudit):
            assert db.scalar(select(func.count()).select_from(model)) == 1
    assert not any(run_maintenance(settings).values())


def test_cleanup_skips_live_upload_and_unknown_files_then_recovers_crash(station, monkeypatch):
    client, _database, clock, _, _ = station
    monkeypatch.setattr("app.maintenance.utc_now", lambda: clock[0])
    settings = client.app.state.settings
    active = settings.tmp_dir / "ota-upload-abcdefgh.upload"
    abandoned = settings.tmp_dir / "ota-upload-12345678.upload"
    unknown = settings.tmp_dir / "unrecognized.upload"
    for path in (active, abandoned, unknown):
        path.write_bytes(b"data")
        os.utime(path, (0, 0))
    with staging_lock(abandoned):
        pass
    with staging_lock(active):
        report = run_maintenance(settings)
        assert report["deleted_temporary_files"] == 1
        assert active.exists() and unknown.exists() and not abandoned.exists()
    assert run_maintenance(settings)["deleted_temporary_files"] == 1
    assert unknown.exists()


def test_audit_distinguishes_damage_keeps_metadata_and_recovers(station, monkeypatch):
    client, database, clock, _, release_id = station
    settings = client.app.state.settings
    monkeypatch.setattr("app.maintenance.utc_now", lambda: clock[0])
    content = b"test"
    digest = hashlib.sha256(content).hexdigest()
    with database.session() as db, db.begin():
        release = db.get(Release, release_id)
        release.artifact_sha256 = digest
        release.storage_key = f"{digest}.bin"
    path = settings.firmware_dir / f"{digest}.bin"
    path.write_bytes(content)
    orphan = settings.firmware_dir / "orphan.bin"
    orphan.write_bytes(b"leave me")
    assert run_audit(settings)["integrity"]["failures"] == []
    for bytes_value, status in (
        (b"evil", "sha256_mismatch"),
        (b"truncated", "size_mismatch"),
        (None, "missing"),
    ):
        if bytes_value is None:
            path.unlink()
        else:
            path.write_bytes(bytes_value)
        result = run_audit(settings)["integrity"]
        assert result["failures"][0]["status"] == status
        assert "orphan.bin" in result["orphan_files"]
        with database.session() as db:
            release = db.get(Release, release_id)
            assert release_availability(settings.firmware_dir, release) == status
            assert release_response(release, settings.firmware_dir)["integrity_reason"]
            assert release.size == 4 and release.state == "available"
    path.write_bytes(content)
    with database.session() as db:
        assert release_availability(settings.firmware_dir, db.get(Release, release_id)) == "missing"
    assert run_audit(settings)["integrity"]["failures"] == []
    with database.session() as db:
        assert (
            release_availability(settings.firmware_dir, db.get(Release, release_id)) == "available"
        )
    assert orphan.read_bytes() == b"leave me"


def test_hash_failure_blocks_download_but_valid_release_still_downloads(transfers):
    client, database, _clock, stations, _artifact, content = transfers
    settings = client.app.state.settings
    separate = b"A" * len(content)
    digest = hashlib.sha256(separate).hexdigest()
    path = settings.firmware_dir / f"{digest}.bin"
    path.write_bytes(b"B" * len(content))
    with database.session() as db, db.begin():
        release = db.get(Release, stations[0]["release"])
        release.artifact_sha256 = digest
        release.storage_key = path.name
        attempt = db.get(Attempt, stations[0]["attempt"])
        attempt.to_firmware = {"build": release.build, "sha256": digest}
    result = run_audit(settings)["integrity"]
    assert result["failures"] == [
        {
            "release_id": stations[0]["release"],
            "status": "sha256_mismatch",
            "reason": "Artifact SHA-256 differs from release metadata",
        }
    ]
    assert get_firmware(client, stations[0]).status_code == 404
    assert get_firmware(client, stations[1]).content == content
    path.write_bytes(separate)
    assert get_firmware(client, stations[0]).status_code == 404
    assert run_audit(settings)["integrity"]["failures"] == []
    assert get_firmware(client, stations[0]).content == separate


def test_two_runs_do_not_process_same_batches(station, monkeypatch):
    from app import maintenance

    client, _database, _clock, _, _ = station
    settings = client.app.state.settings
    entered, proceed = Event(), Event()
    original = maintenance._delete_batches

    def paused(*args):
        entered.set()
        assert proceed.wait(10)
        return original(*args)

    monkeypatch.setattr(maintenance, "_delete_batches", paused)
    with ThreadPoolExecutor(max_workers=1) as workers:
        first = workers.submit(run_maintenance, settings)
        assert entered.wait(10)
        try:
            with pytest.raises(MaintenanceBusy):
                run_maintenance(settings)
        finally:
            proceed.set()
        assert first.result(timeout=10)["deleted_check_ins"] == 0


def test_mcp_retention_is_bounded_and_preserves_dedup_and_audit(station, monkeypatch):
    from uuid import uuid4

    from app.db.models import MCPChange
    from app.maintenance import BATCH_SIZE, invalidate_pending

    client, database, clock, _, _ = station
    now = clock[0]
    monkeypatch.setattr("app.maintenance.utc_now", lambda: now)
    identifiers = []
    with database.session() as db, db.begin():
        for index in range(BATCH_SIZE + 1):
            change = MCPChange(
                principal_key="a" * 64,
                client_key="client",
                subject="subject",
                product="test",
                request_id=str(uuid4()),
                action="device.create",
                required_scopes=[],
                payload_json={"name": "private"},
                reason="private",
                result_json={"id": "result"},
                request_hash="b" * 64,
                precondition_hash="c" * 64,
                trace_id=str(index),
                created_at=now - timedelta(days=40),
                expires_at=now - timedelta(days=40),
                status="applied",
                decided_at=now - timedelta(days=31),
            )
            db.add(change)
            db.flush()
            identifiers.append(change.id)
        pending = MCPChange(
            principal_key="a" * 64,
            client_key="client",
            subject="subject",
            product="test",
            request_id=str(uuid4()),
            action="device.create",
            required_scopes=[],
            payload_json={"name": "pending"},
            request_hash="b" * 64,
            precondition_hash="c" * 64,
            trace_id="pending",
            expires_at=now,
        )
        db.add(pending)
        db.flush()
        pending_id = pending.id
    report = run_maintenance(client.app.state.settings)
    assert report["expired_mcp_changes"] == 1
    assert report["redacted_mcp_changes"] == BATCH_SIZE + 1
    with database.session() as db:
        for identifier in identifiers:
            change = db.get(MCPChange, identifier)
            assert (
                change.payload_json is None and change.result_json is None and change.reason is None
            )
            assert change.product == "test" and change.request_hash == "b" * 64
        assert db.get(MCPChange, pending_id).status == "expired"
        assert db.get(MCPChange, pending_id).payload_json == {"name": "pending"}
        assert db.scalar(select(AdminAudit).where(AdminAudit.object_id == pending_id)) is not None
    assert run_maintenance(client.app.state.settings)["redacted_mcp_changes"] == 0
    assert invalidate_pending(database, now) == 0
    with database.session() as db, db.begin():
        db.add(
            MCPChange(
                principal_key="d" * 64,
                client_key="client",
                subject="subject",
                product="test",
                request_id=str(uuid4()),
                action="device.create",
                required_scopes=[],
                request_hash="b" * 64,
                precondition_hash="c" * 64,
                trace_id="disabled",
                expires_at=now + timedelta(minutes=10),
            )
        )
    assert invalidate_pending(database, now) == 1
    assert invalidate_pending(database, now) == 0
    with database.session() as db:
        disabled = db.scalar(select(MCPChange).where(MCPChange.trace_id == "disabled"))
        assert disabled.status == "failed" and disabled.error_code == "mcp_disabled"


def test_invalidating_empty_pending_store_never_writes(station):
    from sqlalchemy import event

    from app.maintenance import invalidate_pending

    _, database, clock, _, _ = station
    statements = []

    def collect(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())

    event.listen(database.engine, "before_cursor_execute", collect)
    try:
        assert invalidate_pending(database, clock[0]) == 0
    finally:
        event.remove(database.engine, "before_cursor_execute", collect)
    assert statements and all(statement.startswith("SELECT") for statement in statements)
