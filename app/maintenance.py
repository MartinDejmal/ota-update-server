"""Bounded retention and explicit artifact audits under a renewable SQLite lease."""

import hashlib
import re
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, exists, null, or_, select, text, update

from app.config import Settings
from app.db import Database
from app.db.models import (
    AdminAudit,
    Attempt,
    CheckIn,
    MaintenanceLease,
    MCPChange,
    Offer,
    Release,
    RequestDedup,
    utc_now,
)
from app.firmware.staging import staging_lock
from app.policy import expire_attempts
from app.storage import Storage

BATCH_SIZE = 100
LEASE_SECONDS = 300
OFFER_RETENTION_DAYS = 90
TEMPORARY_RETENTION_HOURS = 24
UPLOAD_NAME = re.compile(r"ota-upload-[a-z0-9_]{8}\.upload\Z")


class MaintenanceBusy(RuntimeError):
    """Another worker owns maintenance, or this worker lost its expired lease."""


class Lease:
    def __init__(self, database: Database):
        self.database = database
        self.owner = str(uuid4())

    def acquire(self) -> None:
        with self.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            now = utc_now()
            lease = db.get(MaintenanceLease, "maintenance")
            if lease is not None and lease.expires_at > now:
                raise MaintenanceBusy("Maintenance is already running")
            if lease is None:
                lease = MaintenanceLease(name="maintenance", owner=self.owner)
                db.add(lease)
            lease.owner = self.owner
            lease.expires_at = now + timedelta(seconds=LEASE_SECONDS)

    def renew(self, db) -> None:
        # Caller holds BEGIN IMMEDIATE for the entire batch, so even an expired
        # lease cannot be taken over while this transaction changes data/files.
        lease = db.get(MaintenanceLease, "maintenance")
        if lease is None or lease.owner != self.owner:
            raise MaintenanceBusy("Maintenance lease was taken over; stopping")
        lease.expires_at = utc_now() + timedelta(seconds=LEASE_SECONDS)

    @contextmanager
    def batch(self):
        with self.database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            self.renew(db)
            yield db

    def release(self) -> None:
        with self.database.session() as db, db.begin():
            db.execute(
                delete(MaintenanceLease).where(
                    MaintenanceLease.name == "maintenance", MaintenanceLease.owner == self.owner
                )
            )


def inspect_artifact(directory: Path, release: Release, heartbeat=None) -> tuple[str, str | None]:
    digest = release.artifact_sha256
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or release.storage_key != f"{digest}.bin":
        return "unsafe_path", "Storage key is not the expected content-addressed filename"
    path = directory / release.storage_key
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return "unsafe_path", "Artifact is not a regular file"
        if info.st_size != release.size:
            return "size_mismatch", f"Expected {release.size} bytes; found {info.st_size}"
        hasher = hashlib.sha256()
        renewed = time.monotonic()
        with path.open("rb") as file:
            while chunk := file.read(65536):
                hasher.update(chunk)
                if heartbeat is not None and time.monotonic() - renewed >= 30:
                    heartbeat()
                    renewed = time.monotonic()
        if hasher.hexdigest() != digest:
            return "sha256_mismatch", "Artifact SHA-256 differs from release metadata"
        return "ok", None
    except FileNotFoundError:
        return "missing", "Artifact file is missing"
    except OSError:
        return "unreadable", "Artifact file cannot be read"


def audit_artifacts(database: Database, storage: Storage, now: datetime, *, lease=None) -> dict:
    """Recheck bytes, retaining release metadata and previous administrative evidence."""
    report: dict = {"checked": 0, "failures": [], "orphan_files": []}
    previous_id = ""

    def heartbeat():
        if lease is not None:
            with lease.batch():
                pass

    while True:
        heartbeat()
        with database.session() as db:
            release = db.scalar(
                select(Release).where(Release.id > previous_id).order_by(Release.id).limit(1)
            )
        if release is None:
            break
        previous_id = release.id
        status, reason = inspect_artifact(storage.firmware_dir, release, heartbeat)
        with database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            if lease is not None:
                lease.renew(db)
            current = db.get(Release, release.id)
            assert current is not None
            if current.integrity_status != status:
                db.add(
                    AdminAudit(
                        actor="maintenance",
                        action="release.integrity",
                        object_type="release",
                        object_id=release.id,
                        received_at=now,
                        change_json={"previous_status": current.integrity_status, "status": status},
                        reason=reason,
                    )
                )
            current.integrity_status = status
            current.integrity_checked_at = now
            current.integrity_reason = reason
        report["checked"] += 1
        if status != "ok":
            report["failures"].append(
                {"release_id": release.id, "status": status, "reason": reason}
            )
    with database.session() as db:
        referenced = set(db.scalars(select(Release.storage_key)))
    report["orphan_files"] = sorted(
        path.name for path in storage.firmware_dir.iterdir() if path.name not in referenced
    )
    return report


def _delete_batches(lease: Lease, model, predicate) -> int:
    total = 0
    while True:
        with lease.batch() as db:
            # request_dedup has a composite primary key.
            columns = list(model.__table__.primary_key.columns)
            rows = db.execute(select(*columns).where(predicate).limit(BATCH_SIZE)).all()
            for row in rows:
                if model is Offer:
                    db.execute(
                        update(CheckIn).where(CheckIn.offer_id == row[0]).values(offer_id=None)
                    )
                db.execute(
                    delete(model).where(*(column == value for column, value in zip(columns, row)))
                )
            total += len(rows)
        if len(rows) < BATCH_SIZE:
            return total


def cleanup_temporary(storage: Storage, lease: Lease, now: datetime) -> int:
    cutoff = (now - timedelta(hours=TEMPORARY_RETENTION_HOURS)).timestamp()
    removed = 0
    for path in storage.tmp_dir.iterdir():
        if not UPLOAD_NAME.fullmatch(path.name):
            continue
        with lease.batch():
            try:
                info = path.lstat()
                marker = path.with_suffix(".lock")
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                    continue
                if marker.is_symlink() or not marker.is_file():
                    continue
                with staging_lock(path, blocking=False):
                    path.unlink()
                    removed += 1
                marker.unlink(missing_ok=True)
            except (OSError, BlockingIOError):
                # Locked uploads belong to live workers, regardless of age.
                continue
    return removed


def _finish_pending(db, changes: list[MCPChange], now: datetime, *, status: str, code: str) -> None:
    for change in changes:
        change.status = status
        change.decided_at = now
        change.decided_by = "maintenance"
        change.error_code = code
        db.add(
            AdminAudit(
                actor="maintenance",
                action=f"mcp.change.{status}",
                object_type="mcp_change",
                object_id=change.id,
                received_at=now,
                change_json={"status": status, "error_code": code, "trace_id": change.trace_id},
            )
        )


def invalidate_pending(database: Database, now: datetime) -> int:
    """Fail closed after disabling writes; an empty proposal store causes no writes."""
    total = 0
    while True:
        with database.session() as db:
            if (
                db.scalar(select(MCPChange.id).where(MCPChange.status == "pending").limit(1))
                is None
            ):
                return total
        with database.session() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            changes = list(
                db.scalars(select(MCPChange).where(MCPChange.status == "pending").limit(BATCH_SIZE))
            )
            _finish_pending(db, changes, now, status="failed", code="mcp_disabled")
            total += len(changes)
        if len(changes) < BATCH_SIZE:
            return total


def maintain_changes(lease: Lease, now: datetime) -> dict[str, int]:
    report = {"expired_mcp_changes": 0, "redacted_mcp_changes": 0}
    while True:
        with lease.batch() as db:
            changes = list(
                db.scalars(
                    select(MCPChange)
                    .where(MCPChange.status == "pending", MCPChange.expires_at <= now)
                    .order_by(MCPChange.expires_at, MCPChange.id)
                    .limit(BATCH_SIZE)
                )
            )
            _finish_pending(db, changes, now, status="expired", code="change_expired")
            report["expired_mcp_changes"] += len(changes)
        if len(changes) < BATCH_SIZE:
            break
    cutoff = now - timedelta(days=30)
    while True:
        with lease.batch() as db:
            identifiers = list(
                db.scalars(
                    select(MCPChange.id)
                    .where(
                        MCPChange.status != "pending",
                        or_(
                            MCPChange.decided_at <= cutoff,
                            (MCPChange.decided_at.is_(None)) & (MCPChange.expires_at <= cutoff),
                        ),
                        or_(
                            MCPChange.payload_json.is_not(None),
                            MCPChange.reason.is_not(None),
                            MCPChange.result_json.is_not(None),
                        ),
                    )
                    .order_by(MCPChange.created_at, MCPChange.id)
                    .limit(BATCH_SIZE)
                )
            )
            if identifiers:
                db.execute(
                    update(MCPChange)
                    .where(MCPChange.id.in_(identifiers), MCPChange.status != "pending")
                    .values(payload_json=null(), reason=None, result_json=null())
                )
            report["redacted_mcp_changes"] += len(identifiers)
        if len(identifiers) < BATCH_SIZE:
            return report


def _run(settings: Settings, *, retention: bool, audit: bool) -> dict:
    database = Database(settings)
    lease = Lease(database)
    acquired = False
    try:
        database.verify_schema()
        storage = Storage(settings.data_dir)
        storage.verify_ready()
        lease.acquire()
        acquired = True
        now = utc_now()
        report: dict = {}
        if retention:
            report.update(maintain_changes(lease, now))
            total = 0
            while True:
                with lease.batch() as db:
                    count = expire_attempts(db, None, settings, now)
                total += count
                if not count:
                    break
            report["expired_attempts"] = total
            report["deleted_request_dedup"] = _delete_batches(
                lease, RequestDedup, RequestDedup.expires_at <= now
            )
            # Attempts retain their offers; contact retention is independent of evidence.
            report["deleted_offers"] = _delete_batches(
                lease,
                Offer,
                (Offer.expires_at < now - timedelta(days=OFFER_RETENTION_DAYS))
                & ~exists(select(Attempt.id).where(Attempt.offer_id == Offer.id)),
            )
            report["deleted_check_ins"] = _delete_batches(
                lease,
                CheckIn,
                CheckIn.received_at < now - timedelta(days=settings.checkin_retention_days),
            )
            report["deleted_temporary_files"] = cleanup_temporary(storage, lease, now)
        if audit:
            report["integrity"] = audit_artifacts(database, storage, now, lease=lease)
        return report
    finally:
        try:
            if acquired:
                lease.release()
        finally:
            database.dispose()


def run_maintenance(settings: Settings, *, audit: bool = False) -> dict:
    return _run(settings, retention=True, audit=audit)


def run_audit(settings: Settings) -> dict:
    return _run(settings, retention=False, audit=True)
