"""Explicit database lifecycle and packaged Alembic upgrades."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import URL, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

HEAD_REVISION = "0002_release_image_metadata"


def migration_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    return config


def known_revisions(revisions: list[str]) -> None:
    try:
        scripts = ScriptDirectory.from_config(migration_config())
        for revision in revisions:
            scripts.get_revision(revision)
    except CommandError as exc:
        raise SchemaError(
            "Unknown database revision. Restore a compatible version before upgrading."
        ) from exc


class SchemaError(RuntimeError):
    """The database needs a deliberate migration or legacy conversion."""


class Database:
    def __init__(self, settings: Any) -> None:
        self.path = (Path(settings.data_dir) / "ota.sqlite").resolve()
        self.engine = create_engine(
            URL.create("sqlite", database=str(self.path)),
            connect_args={"check_same_thread": False, "timeout": 5},
        )
        event.listen(self.engine, "connect", self._configure_connection)
        self.session_factory = sessionmaker(self.engine, expire_on_commit=False)

    @staticmethod
    def _configure_connection(connection: sqlite3.Connection, record: Any) -> None:
        cursor = connection.cursor()
        for pragma in ("foreign_keys=ON", "busy_timeout=5000", "synchronous=FULL"):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self.session_factory() as session:
            yield session

    def verify_schema(self) -> None:
        if not self.path.is_file():
            raise SchemaError("Database is absent. Run ota-server db upgrade.")
        with self.engine.connect() as connection:
            if "alembic_version" not in inspect(connection).get_table_names():
                raise SchemaError(
                    "Unversioned database. Back up and convert legacy data separately."
                )
            revisions: list[str] = list(
                connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            )
            if revisions != [HEAD_REVISION]:
                raise SchemaError(
                    "Database revision does not match this server. Run db upgrade or restore a compatible backup."
                )

    def upgrade(self) -> None:
        # Inspect a legacy database read-only before SQLite can create sidecar files.
        if self.path.is_file():
            with sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True) as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if tables and "alembic_version" not in tables:
                    raise SchemaError(
                        "Legacy database is unchanged. Back up and convert it separately before upgrading."
                    )
                if "alembic_version" in tables:
                    stored_revisions = [
                        row[0]
                        for row in connection.execute("SELECT version_num FROM alembic_version")
                    ]
                    known_revisions(stored_revisions)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()
            config = migration_config()
            config.attributes["connection"] = connection
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                locked_tables = inspect(connection).get_table_names()
                if locked_tables and "alembic_version" not in locked_tables:
                    raise SchemaError(
                        "Unversioned database. Back up before converting legacy data."
                    )
                if "alembic_version" in locked_tables:
                    locked_revisions: list[str] = list(
                        connection.execute(text("SELECT version_num FROM alembic_version"))
                        .scalars()
                        .all()
                    )
                    known_revisions(locked_revisions)
                command.upgrade(config, "head")
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def dispose(self) -> None:
        self.engine.dispose()
