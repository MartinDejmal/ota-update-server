import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, inspect, text
from sqlalchemy.exc import IntegrityError

from app.db import Database, SchemaError
from app.db.models import Attempt, CheckIn, Deployment, Device, Offer, Release, RequestDedup


@pytest.fixture
def database(tmp_path):
    db = Database(SimpleNamespace(data_dir=tmp_path))
    db.upgrade()
    yield db
    db.dispose()


def seed(database):
    with database.session() as session:
        compatibility = {
            "product": "meteo",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "prod",
        }
        session.add(Device(id="device", name="test", **compatibility))
        session.add(
            Release(
                id="release",
                build=1,
                version="1",
                artifact_sha256="a" * 64,
                size=1,
                storage_key="a.bin",
                **compatibility,
            )
        )
        session.commit()
        session.add(Deployment(id="deployment", device_id="device", release_id="release"))
        session.commit()
        session.add(
            CheckIn(
                id="contact",
                device_id="device",
                request_id="request",
                firmware={},
                decision="offered",
            )
        )
        session.commit()
        session.add(
            Offer(
                id="offer",
                deployment_id="deployment",
                check_in_id="contact",
                expires_at=datetime.now(UTC),
                manifest={},
            )
        )
        session.commit()


def test_upgrade_restart_and_pragmas(database):
    database.upgrade()
    database.verify_schema()
    seed(database)
    database.dispose()
    database.verify_schema()
    with database.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert connection.exec_driver_sql("PRAGMA synchronous").scalar() == 2
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
        assert len(inspect(connection).get_table_names()) == 16


def test_distinct_sessions_enforce_single_active_and_open(database):
    seed(database)
    with database.session() as second:
        second.add(Deployment(device_id="device", release_id="release"))
        with pytest.raises(IntegrityError):
            second.commit()
    fields = {
        "offer_id": "offer",
        "device_id": "device",
        "deployment_id": "deployment",
        "body_digest": "b" * 64,
        "from_firmware": {},
        "to_firmware": {},
    }
    with database.session() as first:
        first.add(Attempt(id="attempt", **fields))
        first.commit()
    with database.session() as second:
        second.add(Attempt(**fields))
        with pytest.raises(IntegrityError):
            second.commit()
    with database.session() as session:
        session.add(Deployment(device_id="missing", release_id="release"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_contact_retention_keeps_attempt_and_dedup_with_utc(database):
    seed(database)
    expires = datetime(2026, 12, 14, 14, tzinfo=timezone(timedelta(hours=2)))
    with database.session() as session:
        session.add(
            RequestDedup(
                device_id="device",
                request_id="request",
                body_digest="d",
                response={},
                expires_at=expires,
            )
        )
        session.add(
            Attempt(
                id="attempt",
                offer_id="offer",
                device_id="device",
                deployment_id="deployment",
                body_digest="b",
                from_firmware={},
                to_firmware={},
            )
        )
        session.commit()
        session.execute(delete(CheckIn))
        session.commit()
    with database.session() as session:
        assert session.get(Offer, "offer").check_in_id is None
        assert session.get(Attempt, "attempt") is not None
        persisted = session.get(RequestDedup, ("device", "request"))
        assert persisted.expires_at == expires
        assert persisted.expires_at.utcoffset() == timedelta(0)
        assert persisted.expires_at <= expires


def test_legacy_and_unknown_schema_refused_without_change(tmp_path):
    path = tmp_path / "ota.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE devices (id TEXT)")
        connection.execute("INSERT INTO devices VALUES ('legacy')")
    before = path.read_bytes()
    database = Database(SimpleNamespace(data_dir=tmp_path))
    with pytest.raises(SchemaError):
        database.upgrade()
    assert path.read_bytes() == before
    with pytest.raises(SchemaError):
        database.verify_schema()
    database.dispose()


def test_wrong_revision_refused(database):
    with database.engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num='future'"))
    with pytest.raises(SchemaError):
        database.verify_schema()
    with pytest.raises(SchemaError):
        database.upgrade()


def test_failed_migration_rolls_back_ddl(tmp_path, monkeypatch):
    from app.db import command

    database = Database(SimpleNamespace(data_dir=tmp_path))

    def failed_upgrade(config, revision):
        connection = config.attributes["connection"]
        connection.exec_driver_sql("CREATE TABLE partial_schema (id TEXT)")
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr(command, "upgrade", failed_upgrade)
    with pytest.raises(RuntimeError, match="simulated migration failure"):
        database.upgrade()
    with database.engine.connect() as connection:
        assert inspect(connection).get_table_names() == []
    database.dispose()


def test_concurrent_upgrade(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    # Alembic's EnvironmentContext is global within a process. Separate processes
    # would use SQLite's same write lock; test the lock directly with two engines.
    first = Database(SimpleNamespace(data_dir=tmp_path))
    first.upgrade()
    second = Database(SimpleNamespace(data_dir=tmp_path))
    with first.engine.connect() as held:
        held.exec_driver_sql("BEGIN IMMEDIATE")
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(second.upgrade)
            held.commit()
            waiting.result(timeout=10)
    first.verify_schema()
    second.verify_schema()
    first.dispose()
    second.dispose()


def test_frozen_migration_matches_models(database):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db.models import Base

    with database.engine.connect() as connection:
        context = MigrationContext.configure(connection)
        assert compare_metadata(context, Base.metadata) == []


@pytest.mark.parametrize("revision", ["0001_initial", "0005_maintenance"])
def test_upgrade_retains_existing_release_and_admin(tmp_path, revision):
    from alembic import command

    from app.db import migration_config
    from app.db.models import AdminCredential

    database = Database(SimpleNamespace(data_dir=tmp_path))
    try:
        config = migration_config()
        with database.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
            connection.execute(
                text("""
                    INSERT INTO releases
                        (id, build, version, artifact_sha256, size, storage_key, notes, state,
                        created_at, product, hardware_revision, chip, ota_layout, signing_profile)
                    VALUES
                        ('existing', 42, '1.0', :hash, 128, :key, 'preserve', 'withdrawn',
                        '2026-12-14T16:00:00.000000Z', 'meteo', 'v1', 'esp32', 'ab', 'prod')
                    """),
                {"hash": "a" * 64, "key": "a" * 64 + ".bin"},
            )
            connection.exec_driver_sql(
                "INSERT INTO admin_credentials VALUES"
                " (1, 'admin', 'existing-hash', '2026-12-14T16:00:00.000000Z')"
            )
        with pytest.raises(SchemaError):
            database.verify_schema()
        database.upgrade()
        database.verify_schema()
        with database.session() as session:
            release = session.get(Release, "existing")
            assert release.build == 42
            assert release.notes == "preserve"
            assert release.state == "withdrawn"
            assert release.image_metadata is None
            assert session.get(AdminCredential, 1).password_hash == "existing-hash"
    finally:
        database.dispose()


def test_upgrade_from_stage2_preserves_existing_device_contact_and_offer(tmp_path):
    from alembic import command

    from app.db import migration_config

    database = Database(SimpleNamespace(data_dir=tmp_path))
    try:
        config = migration_config()
        with database.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0002_release_image_metadata")
            connection.exec_driver_sql(
                """
                INSERT INTO devices
                    (id, name, created_at, product, hardware_revision, chip, ota_layout, signing_profile)
                VALUES ('device', 'original', '2026-12-14T16:00:00.000000Z', 'meteo', 'v1', 'esp32', 'ab', 'prod')
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO check_ins
                    (id, device_id, request_id, received_at, firmware, decision)
                VALUES ('contact', 'device', 'request', '2026-12-14T16:00:00.000000Z',
                        '{"build":42}', 'no_assignment')
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO releases
                    (id, build, version, artifact_sha256, size, storage_key, notes, state,
                     created_at, product, hardware_revision, chip, ota_layout, signing_profile)
                VALUES ('release', 43, '2.0', 'hash', 128, 'hash.bin', '', 'available',
                        '2026-12-14T16:00:00.000000Z', 'meteo', 'v1', 'esp32', 'ab', 'prod')
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO deployments
                    (id, device_id, release_id, control_state, result_state, retry_generation,
                     generation_started_at, created_at)
                VALUES ('deployment', 'device', 'release', 'active', 'offered', 0,
                        '2026-12-14T16:00:00.000000Z', '2026-12-14T16:00:00.000000Z')
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO offers (id, deployment_id, check_in_id, created_at, expires_at, manifest)
                VALUES ('offer', 'deployment', 'contact', '2026-12-14T16:00:00.000000Z',
                        '2026-12-14T16:10:00.000000Z', '{}')
                """
            )
        database.upgrade()
        database.verify_schema()
        with database.session() as session:
            device = session.get(Device, "device")
            assert device.name == "original" and device.ota_slot_size is None
            contact = session.get(CheckIn, "contact")
            assert contact.firmware == {"build": 42}
            assert contact.ota_slot_size is None and contact.reset_reason is None
            offer = session.get(Offer, "offer")
            assert offer.check_in_id == "contact"
            assert offer.from_firmware is None and offer.retry_generation == 0
    finally:
        database.dispose()


def test_mcp_change_dedup_status_and_nullable_json(database):
    from uuid import uuid4

    from app.db.models import MCPChange

    fields = {
        "principal_key": "a" * 64,
        "client_key": "raw-client",
        "subject": "raw-subject",
        "product": "test",
        "request_id": str(uuid4()),
        "action": "device.create",
        "required_scopes": ["ota:devices:create"],
        "request_hash": "b" * 64,
        "precondition_hash": "c" * 64,
        "trace_id": "trace",
        "expires_at": datetime.now(UTC),
    }
    with database.session() as db, db.begin():
        change = MCPChange(**fields)
        db.add(change)
        db.flush()
        identifier = change.id
    with database.session() as db:
        persisted = db.get(MCPChange, identifier)
        assert persisted.required_scopes == ["ota:devices:create"]
        assert persisted.payload_json is None and persisted.result_json is None
        assert persisted.created_at.utcoffset() == timedelta(0)
        assert db.execute(
            text("SELECT payload_json IS NULL, result_json IS NULL FROM mcp_changes WHERE id=:id"),
            {"id": identifier},
        ).one() == (1, 1)
    with database.session() as db, pytest.raises(IntegrityError):
        db.add(MCPChange(**fields))
        db.commit()
    with database.session() as db, db.begin():
        db.add(MCPChange(**{**fields, "client_key": "another-client"}))
    with database.session() as db, pytest.raises(IntegrityError):
        db.add(MCPChange(**{**fields, "request_id": str(uuid4()), "status": "unknown"}))
        db.commit()
