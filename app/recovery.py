"""Offline, whole-volume snapshots and restoration into isolated empty storage.

No SQLite connection is ever opened against backup input or source storage:
verification replays WAL on a disposable private copy instead.
"""

import hashlib
import json
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from app.db import HEAD_REVISION


class RecoveryError(RuntimeError):
    """The snapshot or restore target is unsafe or failed verification."""


def _inventory(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise RecoveryError("Data directory must be a real directory")
    files = {}
    for path in sorted(directory.rglob("*")):
        mode = path.lstat().st_mode
        if path.is_symlink() or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise RecoveryError(f"Unsupported file type: {path.relative_to(directory)}")
        if stat.S_ISREG(mode):
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            files[path.relative_to(directory).as_posix()] = {
                "size": path.stat().st_size,
                "sha256": digest,
            }
    return files


def _copy(source: Path, destination: Path) -> dict:
    before = _inventory(source)
    shutil.copytree(source, destination, dirs_exist_ok=True)
    if _inventory(source) != before or _inventory(destination) != before:
        raise RecoveryError("Source changed during copy; stop all writers and retry")
    return before


def _verify_copy(directory: Path) -> dict:
    if any(not (directory / name).is_dir() for name in ("firmware", "tmp")):
        raise RecoveryError("Required firmware/tmp directory is absent")
    database = directory / "ota.sqlite"
    if not database.is_file():
        raise RecoveryError("Database is absent")
    try:
        with closing(sqlite3.connect(database)) as connection:
            revisions = [
                r[0] for r in connection.execute("SELECT version_num FROM alembic_version")
            ]
            if revisions != [HEAD_REVISION]:
                raise RecoveryError("Database revision does not match this server")
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RecoveryError("SQLite integrity_check failed")
            if connection.execute("PRAGMA foreign_key_check").fetchone():
                raise RecoveryError("SQLite foreign_key_check failed")
            releases = connection.execute(
                "SELECT id, storage_key, size, artifact_sha256 FROM releases"
            ).fetchall()
            for release_id, key, size, digest in releases:
                # Storage keys are flat; reject absolute and traversal paths on all hosts.
                if not key or "/" in key or "\\" in key or ":" in key or key in {".", ".."}:
                    raise RecoveryError(f"Unsafe artifact path for release {release_id}")
                if (
                    not isinstance(digest, str)
                    or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                    or key != f"{digest}.bin"
                ):
                    raise RecoveryError(f"Invalid artifact metadata for release {release_id}")
                artifact = directory / "firmware" / key
                if not artifact.is_file() or artifact.is_symlink():
                    raise RecoveryError(f"Missing artifact for release {release_id}")
                with artifact.open("rb") as source:
                    actual = hashlib.file_digest(source, "sha256").hexdigest()
                if artifact.stat().st_size != size or actual != digest:
                    raise RecoveryError(f"Artifact size/hash mismatch for release {release_id}")
            counts = {}
            for table in (
                "devices",
                "deployments",
                "ota_attempts",
                "ota_events",
                "download_requests",
                "firmware_observations",
                "admin_sessions",
                "admin_audit",
                "mcp_changes",
            ):
                counts[table] = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            active = connection.execute(
                "SELECT count(*) FROM deployments WHERE control_state='active'"
            ).fetchone()[0]
            revoked = connection.execute(
                "SELECT count(*) FROM devices WHERE token_digest IS NULL"
            ).fetchone()[0]
        return {
            "schema_revision": HEAD_REVISION,
            "integrity_check": "ok",
            "foreign_key_check": "ok",
            "verified_releases": len(releases),
            "counts": counts,
            "active_assignments_to_review": active,
            "revoked_device_tokens": revoked,
        }
    except sqlite3.Error as exc:
        raise RecoveryError(f"SQLite verification failed: {exc}") from exc


def verify_recovery(data_dir: Path) -> dict:
    """Verify without modifying the input, including its WAL/SHM sidecars."""
    with tempfile.TemporaryDirectory(prefix="ota-verify-") as temporary:
        copied = Path(temporary) / "data"
        _copy(data_dir, copied)
        return _verify_copy(copied)


def _disjoint(source: Path, destination: Path) -> None:
    if source == destination or source in destination.parents or destination in source.parents:
        raise RecoveryError("Source and destination must be separate, non-nested directories")


def create_backup(
    data_dir: Path, destination: Path, *, server_version: str, offline: bool = False
) -> dict:
    """Copy all data with hashes. Caller must stop application AND maintenance."""
    if not offline:
        raise RecoveryError("Stop all application and maintenance writers; pass --offline")
    if not server_version.strip():
        raise RecoveryError("An immutable server image/version identifier is required")
    source, target = data_dir.resolve(), destination.resolve()
    _disjoint(source, target)
    if destination.is_symlink() or target.exists():
        raise RecoveryError("Backup destination must not exist")
    target.mkdir(mode=0o700, parents=True)
    files = _copy(source, target / "data")
    report = verify_recovery(target / "data")
    manifest = {
        "format_version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "server_version": server_version,
        "schema_revision": HEAD_REVISION,
        "files": files,
        "verification": report,
    }
    # Published last: a failed/incomplete copy has no manifest and cannot restore.
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def restore_backup(backup_dir: Path, destination: Path, *, offline: bool = False) -> dict:
    """Validate before touching target; revoke admin sessions only in restored data."""
    if not offline:
        raise RecoveryError("Use isolated offline storage and pass --offline")
    started = datetime.now(UTC)
    source, target = backup_dir.resolve(), destination.resolve()
    _disjoint(source, target)
    if destination.is_symlink():
        raise RecoveryError("Restore target must not be a symlink")
    # Docker initializes a new volume with these empty directories from the image.
    if target.exists() and (
        not target.is_dir()
        or any(
            p.name not in {"firmware", "tmp"}
            or p.is_symlink()
            or not p.is_dir()
            or any(p.iterdir())
            for p in target.iterdir()
        )
    ):
        raise RecoveryError("Restore target must be empty (empty firmware/tmp are allowed)")
    try:
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecoveryError("Missing or invalid backup manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
        raise RecoveryError("Unsupported backup format")
    if manifest.get("schema_revision") != HEAD_REVISION:
        raise RecoveryError("Backup schema revision does not match this server")
    if _inventory(source / "data") != manifest.get("files"):
        raise RecoveryError("Backup file manifest mismatch")
    verify_recovery(source / "data")
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    copied = _copy(source / "data", target)
    if copied != manifest["files"]:
        raise RecoveryError("Backup changed during restoration")
    _verify_copy(target)
    try:
        with closing(sqlite3.connect(target / "ota.sqlite")) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            revoked = connection.execute("DELETE FROM admin_sessions").rowcount
            invalidated = connection.execute(
                "UPDATE mcp_changes SET status='failed', decided_at=?, "
                "decided_by='offline-recovery', error_code='recovery_restored' "
                "WHERE status='pending'",
                (datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),),
            ).rowcount
            connection.execute(
                "INSERT INTO admin_audit "
                "(id, actor, action, object_type, object_id, received_at, change_json, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid4()),
                    "offline-recovery",
                    "recovery.restore",
                    "database",
                    "ota.sqlite",
                    datetime.now(UTC).isoformat(),
                    json.dumps(
                        {"revoked_sessions": revoked, "invalidated_mcp_changes": invalidated}
                    ),
                    "Restored verified offline backup; review assignments and token revocations",
                ),
            )
    except sqlite3.Error as exc:
        raise RecoveryError(f"Could not invalidate restored sessions: {exc}") from exc
    report = _verify_copy(target)
    report.update(
        {
            "source_server_version": manifest.get("server_version"),
            "backup_created_at": manifest.get("created_at"),
            "revoked_sessions": revoked,
            "invalidated_mcp_changes": invalidated,
            "restored_at": datetime.now(UTC).isoformat(),
            "duration_seconds": (datetime.now(UTC) - started).total_seconds(),
        }
    )
    return report
