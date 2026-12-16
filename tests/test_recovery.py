import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import HEAD_REVISION, Database
from app.db.models import AdminSession, Attempt, Deployment, Device, Offer, OtaEvent, Release
from app.main import create_app
from app.recovery import (
    RecoveryError,
    _inventory,
    create_backup,
    restore_backup,
    verify_recovery,
)
from app.security.admin import COOKIE, digest
from app.security.admin_commands import create_admin
from app.security.device import device_token_digest, new_device_token
from app.storage import Storage


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "original"
    settings = Settings(public_base_url="https://ota.test", data_dir=path)
    database = Database(settings)
    database.upgrade()
    Storage(path).initialize()
    create_admin(database, "admin", "a-long-test-password-123")
    now = datetime.now(UTC)
    artifact = b"preserved firmware image"
    sha = hashlib.sha256(artifact).hexdigest()
    compatibility = {
        "product": "test",
        "hardware_revision": "1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }
    with database.session() as session, session.begin():
        session.add(
            Release(
                id="release",
                build=1,
                version="1",
                artifact_sha256=sha,
                size=len(artifact),
                storage_key=sha + ".bin",
                **compatibility,
            )
        )
        session.add(Device(id="revoked", name="revoked", token_digest=None, **compatibility))
        session.add(
            AdminSession(
                id=digest("old-session"),
                credential_id=1,
                csrf_digest=digest("csrf"),
                created_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
    (path / "firmware" / (sha + ".bin")).write_bytes(artifact)
    # Keeping an idle connection open preserves WAL/SHM for the raw-copy scenario.
    connection = sqlite3.connect(path / "ota.sqlite")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(
        "INSERT INTO deployments (id,device_id,release_id,control_state,result_state,"
        "retry_generation,generation_started_at,created_at) VALUES "
        "('success','revoked','release','completed','confirmed',0,?,?),"
        "('failure','revoked','release','cancelled','failed',0,?,?)",
        [now.isoformat()] * 4,
    )
    connection.commit()
    yield path, artifact, sha
    connection.close()
    database.dispose()


def backup(source, tmp_path):
    target = tmp_path / "backup"
    manifest = create_backup(source, target, server_version="ota:test-image", offline=True)
    return target, manifest


def test_offline_roundtrip_preserves_source_and_invalidates_sessions(source, tmp_path):
    original, artifact, sha = source
    before = _inventory(original)
    target, manifest = backup(original, tmp_path)
    assert manifest["schema_revision"] == HEAD_REVISION
    assert "ota.sqlite-wal" in manifest["files"]
    assert manifest["verification"]["counts"]["deployments"] == 2
    assert _inventory(original) == before
    assert verify_recovery(original)["revoked_device_tokens"] == 1
    assert _inventory(original) == before
    backup_before = _inventory(target)
    restored = tmp_path / "restored"
    (restored / "firmware").mkdir(parents=True)
    (restored / "tmp").mkdir()
    report = restore_backup(target, restored, offline=True)
    assert report["revoked_sessions"] == 1
    assert report["counts"]["admin_sessions"] == 0
    assert report["counts"]["deployments"] == 2
    assert report["revoked_device_tokens"] == 1
    assert (restored / "firmware" / (sha + ".bin")).read_bytes() == artifact
    assert _inventory(original) == before
    assert _inventory(target) == backup_before
    settings = Settings(public_base_url="https://ota.test", data_dir=restored)
    with TestClient(create_app(settings), base_url="https://ota.test") as client:
        assert client.get("/admin", headers={"Cookie": f"{COOKIE}=old-session"}).status_code == 401
        import re

        page = client.get("/admin/login")
        csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        response = client.post(
            "/admin/login",
            data={
                "username": "admin",
                "password": "a-long-test-password-123",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.get("/admin").status_code == 200
    with closing(sqlite3.connect(restored / "ota.sqlite")) as connection:
        assert connection.execute(
            "SELECT result_state FROM deployments ORDER BY id"
        ).fetchall() == [("failed",), ("confirmed",)]
        assert connection.execute(
            "SELECT action FROM admin_audit WHERE action='recovery.restore'"
        ).fetchone()


@pytest.mark.parametrize("damage", ["missing", "corrupt", "schema", "sqlite", "foreign_key"])
def test_rejects_bad_snapshot_before_touching_target(source, tmp_path, damage):
    original, _, sha = source
    target, manifest = backup(original, tmp_path)
    data = target / "data"
    if damage == "missing":
        (data / "firmware" / (sha + ".bin")).unlink()
    elif damage == "corrupt":
        (data / "firmware" / (sha + ".bin")).write_bytes(b"corrupt firmware image")
    elif damage == "sqlite":
        (data / "ota.sqlite").write_bytes(b"broken sqlite")
        (data / "ota.sqlite-wal").unlink(missing_ok=True)
        (data / "ota.sqlite-shm").unlink(missing_ok=True)
    else:
        with closing(sqlite3.connect(data / "ota.sqlite")) as connection, connection:
            if damage == "schema":
                connection.execute("UPDATE alembic_version SET version_num='future_revision'")
            else:
                connection.execute("UPDATE deployments SET device_id='absent'")
    # Recompute file hashes to also exercise semantic validation beyond transport checks.
    manifest["files"] = _inventory(data)
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    restored = tmp_path / "restored"
    with pytest.raises(RecoveryError):
        restore_backup(target, restored, offline=True)
    assert not restored.exists()
    assert verify_recovery(original)["integrity_check"] == "ok"


def test_rejects_modified_manifest_and_existing_or_nested_target(source, tmp_path):
    original, _, _ = source
    with pytest.raises(RecoveryError, match="offline"):
        create_backup(original, tmp_path / "backup", server_version="test")
    with pytest.raises(RecoveryError, match="non-nested"):
        create_backup(original, original / "backup", server_version="test", offline=True)
    target, _ = backup(original, tmp_path)
    before = _inventory(original)
    with pytest.raises(RecoveryError, match="empty"):
        restore_backup(target, original, offline=True)
    assert _inventory(original) == before
    (target / "data" / "unexpected").write_bytes(b"unexpected")
    with pytest.raises(RecoveryError, match="manifest mismatch"):
        restore_backup(target, tmp_path / "restore", offline=True)


def test_rejects_unsafe_artifact_reference(source, tmp_path):
    original, _, _ = source
    target, manifest = backup(original, tmp_path)
    with closing(sqlite3.connect(target / "data" / "ota.sqlite")) as connection, connection:
        connection.execute("UPDATE releases SET storage_key='../outside'")
    manifest["files"] = _inventory(target / "data")
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RecoveryError, match="Unsafe artifact"):
        restore_backup(target, tmp_path / "restored", offline=True)


def test_restored_http_history_and_authenticated_download(source, tmp_path):
    original, content, sha = source
    now = datetime.now(UTC)
    device_id, release_id, active_attempt = (str(uuid4()) for _ in range(3))
    token = new_device_token()
    compatibility = {
        "product": "http",
        "hardware_revision": "1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }
    settings = Settings(public_base_url="https://ota.test", data_dir=original)
    database = Database(settings)
    with database.session() as session, session.begin():
        session.add_all(
            [
                Device(
                    id=device_id,
                    name="http",
                    token_digest=device_token_digest(token),
                    **compatibility,
                ),
                Release(
                    id=release_id,
                    build=1,
                    version="1",
                    artifact_sha256=sha,
                    size=len(content),
                    storage_key=sha + ".bin",
                    **compatibility,
                ),
            ]
        )
        session.flush()
        for status in ("confirmed", "failed", "started"):
            deployment = Deployment(
                device_id=device_id,
                release_id=release_id,
                control_state="active" if status == "started" else "cancelled",
                result_state="pending" if status == "started" else status,
            )
            session.add(deployment)
            session.flush()
            offer = Offer(
                deployment_id=deployment.id,
                expires_at=now + timedelta(minutes=10),
                manifest={"build": 1, "sha256": sha},
            )
            session.add(offer)
            session.flush()
            attempt = Attempt(
                id=active_attempt if status == "started" else str(uuid4()),
                device_id=device_id,
                deployment_id=deployment.id,
                offer_id=offer.id,
                status=status,
                body_digest="digest",
                from_firmware={},
                to_firmware={"build": 1, "sha256": sha},
                started_at=now,
                last_activity_at=now,
            )
            session.add(attempt)
            session.flush()
            if status != "started":
                session.add(
                    OtaEvent(
                        attempt_id=attempt.id,
                        sequence=1,
                        body_digest="digest",
                        status=status,
                        running_firmware={"build": 1, "sha256": sha},
                        received_at=now,
                    )
                )
    database.dispose()
    before = _inventory(original)
    target, _ = backup(original, tmp_path)
    restored = tmp_path / "restored"
    restore_backup(target, restored, offline=True)
    settings = Settings(public_base_url="https://ota.test", data_dir=restored)
    with TestClient(create_app(settings), base_url="https://ota.test") as client:
        page = client.get("/admin/login")
        csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        assert (
            client.post(
                "/admin/login",
                data={
                    "username": "admin",
                    "password": "a-long-test-password-123",
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        history = client.get(
            f"/api/v1/admin/devices/{device_id}/history", params={"kind": "ota_event"}
        )
        assert history.status_code == 200
        assert {item["status"] for item in history.json()["items"]} == {"confirmed", "failed"}
        download = client.get(
            f"/api/v1/releases/{release_id}/firmware",
            params={"attempt_id": active_attempt},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert download.status_code == 200
        assert hashlib.sha256(download.content).hexdigest() == sha
        assert download.content == content
        history = client.get(
            f"/api/v1/admin/devices/{device_id}/history", params={"kind": "download"}
        )
        assert history.status_code == 200
        assert history.json()["items"][0]["bytes_sent"] == len(content)
    assert _inventory(original) == before


def test_restore_invalidates_pending_changes_atomically_with_sessions(source, tmp_path):
    from app.db.models import MCPChange

    original, _, _ = source
    settings = Settings(public_base_url="https://ota.test", data_dir=original)
    database = Database(settings)
    with database.session() as db, db.begin():
        for status in ("pending", "applied"):
            db.add(
                MCPChange(
                    principal_key="a" * 64,
                    client_key="client",
                    subject="subject",
                    product="test",
                    request_id=str(uuid4()),
                    action="device.create",
                    required_scopes=[],
                    payload_json={"name": "test"},
                    request_hash="b" * 64,
                    precondition_hash="c" * 64,
                    trace_id=status,
                    status=status,
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            )
    database.dispose()
    target, _ = backup(original, tmp_path)
    restored = tmp_path / "restored"
    report = restore_backup(target, restored, offline=True)
    assert report["invalidated_mcp_changes"] == 1
    assert report["revoked_sessions"] == 1
    with closing(sqlite3.connect(restored / "ota.sqlite")) as connection:
        assert connection.execute(
            "SELECT status, error_code FROM mcp_changes WHERE trace_id='pending'"
        ).fetchone() == ("failed", "recovery_restored")
        assert connection.execute(
            "SELECT status FROM mcp_changes WHERE trace_id='applied'"
        ).fetchone() == ("applied",)
        audit = json.loads(
            connection.execute(
                "SELECT change_json FROM admin_audit WHERE action='recovery.restore'"
            ).fetchone()[0]
        )
        assert audit["invalidated_mcp_changes"] == 1
    with closing(sqlite3.connect(original / "ota.sqlite")) as connection:
        assert connection.execute(
            "SELECT status FROM mcp_changes WHERE trace_id='pending'"
        ).fetchone() == ("pending",)
