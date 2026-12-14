"""Administrator provisioning for the local CLI."""

import warnings
from getpass import GetPassWarning, getpass

from argon2 import PasswordHasher
from sqlalchemy import delete, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Database
from app.db.models import AdminCredential, AdminSession
from app.security.audit import record_admin_change

PASSWORD_HASHER = PasswordHasher()


class AdminCommandError(ValueError):
    """The requested administrator operation could not be completed."""


def _record_change(session: Session, username: str, action: str) -> None:
    record_admin_change(
        session,
        actor=username,
        action=action,
        object_type="admin_credentials",
        object_id="1",
        reason="local CLI",
    )


def _hash_password(password: str) -> str:
    if not password or len(password) > 1024:
        raise AdminCommandError("Enter a password between 1 and 1024 characters.")
    return PASSWORD_HASHER.hash(password)


def create_admin(database: Database, username: str, password: str) -> None:
    username = username.strip()
    if not username or len(username) > 128 or not username.isprintable():
        raise AdminCommandError("Enter a printable username of up to 128 characters.")
    password_hash = _hash_password(password)
    with database.session() as session, session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        if session.get(AdminCredential, 1) is not None:
            raise AdminCommandError("An administrator already exists. Use admin reset-password.")
        session.add(AdminCredential(id=1, username=username, password_hash=password_hash))
        _record_change(session, username, "admin.create")


def reset_admin_password(database: Database, password: str) -> None:
    password_hash = _hash_password(password)
    with database.session() as session, session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        credential = session.get(AdminCredential, 1)
        if credential is None:
            raise AdminCommandError("Create an administrator before resetting the password.")
        credential.password_hash = password_hash
        session.execute(delete(AdminSession).where(AdminSession.credential_id == credential.id))
        _record_change(session, credential.username, "admin.reset_password")


def revoke_admin_sessions(database: Database) -> None:
    with database.session() as session, session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        credential = session.get(AdminCredential, 1)
        if credential is None:
            raise AdminCommandError("Create an administrator before revoking sessions.")
        session.execute(delete(AdminSession).where(AdminSession.credential_id == credential.id))
        _record_change(session, credential.username, "admin.revoke_sessions")


def _prompt_for_password() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            password = getpass("Password: ")
            confirmation = getpass("Confirm password: ")
        except GetPassWarning:
            raise AdminCommandError("Run this command in an interactive terminal.") from None
    if password != confirmation:
        raise AdminCommandError("The passwords did not match.")
    return password


def run_admin_command(settings: Settings, action: str) -> None:
    database = Database(settings)
    try:
        database.verify_schema()
        if action == "create":
            username = input("Administrator username [admin]: ").strip() or "admin"
            create_admin(database, username, _prompt_for_password())
        elif action == "reset-password":
            reset_admin_password(database, _prompt_for_password())
        elif action == "revoke-sessions":
            revoke_admin_sessions(database)
        else:
            raise AdminCommandError("Unknown administrator command.")
    finally:
        database.dispose()
