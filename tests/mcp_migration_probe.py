"""Migrate a copied, populated preceding schema without touching the source."""

import hashlib
import sqlite3
import sys

from alembic import command

from app.config import Settings
from app.db import HEAD_REVISION, Database, migration_config
from app.db.models import Device


def previous() -> None:
    db = Database(Settings())
    db.path.parent.mkdir(parents=True, exist_ok=True)
    with db.engine.connect() as connection:
        config = migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "0005_maintenance")
        connection.commit()
    with db.session() as session, session.begin():
        session.add(
            Device(
                id="a823596b-e289-4bfc-a49c-23bfe3026a95",
                name="previous-schema-sentinel",
                product="migration-only",
                hardware_revision="v1",
                chip="esp32",
                ota_layout="ab",
                signing_profile="test",
                token_digest=None,
            )
        )
    db.dispose()
    original = db.path.with_name("previous.sqlite")
    with sqlite3.connect(db.path) as source, sqlite3.connect(original) as destination:
        source.backup(destination)
    # Upgrade a separate copy; the preceding populated database remains intact.
    with sqlite3.connect(original) as source, sqlite3.connect(db.path) as destination:
        source.backup(destination)
    original.with_suffix(".sha256").write_text(hashlib.sha256(original.read_bytes()).hexdigest())


def verify() -> None:
    db = Database(Settings())
    db.verify_schema()
    with db.session() as session:
        row = session.get(Device, "a823596b-e289-4bfc-a49c-23bfe3026a95")
        assert row is not None and row.name == "previous-schema-sentinel"
    with sqlite3.connect(db.path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            HEAD_REVISION,
        )
        assert connection.execute("SELECT count(*) FROM mcp_changes").fetchone() == (0,)
    original = db.path.with_name("previous.sqlite")
    assert (
        hashlib.sha256(original.read_bytes()).hexdigest()
        == original.with_suffix(".sha256").read_text()
    )
    with sqlite3.connect(f"file:{original}?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0005_maintenance",
        )
    db.dispose()
    # Evidence is checked now; backup later should contain only application data.
    original.unlink()
    original.with_suffix(".sha256").unlink()
    print("Populated 0005 copy migrated; source unchanged and sentinel preserved")


if __name__ == "__main__":
    {"previous": previous, "verify": verify}[sys.argv[1]]()
