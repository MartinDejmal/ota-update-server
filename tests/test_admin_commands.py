from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, AdminCredential, AdminSession
from app.security.admin_commands import (
    PASSWORD_HASHER,
    AdminCommandError,
    create_admin,
    reset_admin_password,
    revoke_admin_sessions,
    run_admin_command,
)


def test_cli_reset_and_revocation_are_audited(tmp_path: Path) -> None:
    settings = Settings(public_base_url="https://ota.example.cz", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    try:
        create_admin(database, "owner", "initial-test-password")
        with pytest.raises(AdminCommandError, match="already exists"):
            create_admin(database, "other", "other-test-password")

        now = datetime.now(UTC)
        with database.session() as session, session.begin():
            session.add(
                AdminSession(
                    id="a" * 64,
                    credential_id=1,
                    csrf_digest="b" * 64,
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
        reset_admin_password(database, "replacement-test-password")
        with database.session() as session:
            owner = session.get(AdminCredential, 1)
            assert owner and owner.username == "owner"
            assert owner.password_hash.startswith("$argon2id$")
            assert PASSWORD_HASHER.verify(owner.password_hash, "replacement-test-password")
            assert session.get(AdminSession, "a" * 64) is None

        revoke_admin_sessions(database)
        with database.session() as session:
            audit = list(session.scalars(select(AdminAudit).order_by(AdminAudit.received_at)))
            assert [entry.action for entry in audit] == [
                "admin.create",
                "admin.reset_password",
                "admin.revoke_sessions",
            ]
            assert all(entry.actor == "owner" and entry.change_json == {} for entry in audit)
    finally:
        database.dispose()


def test_mismatched_cli_password_leaves_db_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(public_base_url="https://ota.example.cz", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    try:
        passwords = iter(("input-value-one", "input-value-two"))
        monkeypatch.setattr("builtins.input", lambda prompt: "owner")
        monkeypatch.setattr("app.security.admin_commands.getpass", lambda prompt: next(passwords))
        with pytest.raises(AdminCommandError, match="did not match"):
            run_admin_command(settings, "create")
        with database.session() as session:
            assert session.get(AdminCredential, 1) is None
            assert session.scalar(select(AdminAudit)) is None
    finally:
        database.dispose()
