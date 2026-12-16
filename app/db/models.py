"""Persisted OTA identities, append-only evidence and mutable projections."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utc_now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    impl = String(32)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("An aware datetime is required")
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def process_result_value(self, value: str | None, dialect: Any) -> datetime | None:
        return datetime.fromisoformat(value) if value else None


class JSONText(TypeDecorator[Any]):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)

    def process_result_value(self, value: str | None, dialect: Any) -> Any:
        return json.loads(value) if value is not None else None


class NullableJSONText(TypeDecorator[Any]):
    """JSON whose absent value is SQL NULL, for redactable proposal details."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)

    def process_result_value(self, value: str | None, dialect: Any) -> Any:
        return json.loads(value) if value is not None else None


class Base(DeclarativeBase):
    pass


class Identified:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))


class Compatibility:
    product: Mapped[str] = mapped_column(String(64))
    hardware_revision: Mapped[str] = mapped_column(String(64))
    chip: Mapped[str] = mapped_column(String(64))
    ota_layout: Mapped[str] = mapped_column(String(64))
    signing_profile: Mapped[str] = mapped_column(String(64))


class Device(Identified, Compatibility, Base):
    __tablename__ = "devices"
    __table_args__ = (Index("ix_devices_created_at_id", "created_at", "id"),)
    name: Mapped[str] = mapped_column(String(128))
    token_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    observed_build: Mapped[int | None]
    observed_artifact_sha256: Mapped[str | None] = mapped_column(String(64))
    last_confirmed_release_id: Mapped[str | None] = mapped_column(
        ForeignKey("releases.id", ondelete="RESTRICT")
    )
    last_confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    battery_mv: Mapped[int | None]
    rssi: Mapped[int | None]
    min_ota_battery_mv: Mapped[int | None]
    ota_slot_size: Mapped[int | None]


class Release(Identified, Compatibility, Base):
    __tablename__ = "releases"
    __table_args__ = (
        UniqueConstraint("product", "build"),
        CheckConstraint("build > 0"),
        CheckConstraint("size > 0"),
        Index("ix_releases_created_at_id", "created_at", "id"),
    )
    build: Mapped[int]
    version: Mapped[str] = mapped_column(String(64))
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int]
    storage_key: Mapped[str] = mapped_column(String(128))
    image_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    notes: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(16), default="available")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    integrity_status: Mapped[str] = mapped_column(
        String(24), default="unchecked", server_default="unchecked"
    )
    integrity_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    integrity_reason: Mapped[str | None] = mapped_column(Text)


class Deployment(Identified, Base):
    __tablename__ = "deployments"
    __table_args__ = (
        Index("ix_deployments_created_at_id", "created_at", "id"),
        Index("ix_deployments_device_time", "device_id", "created_at", "id"),
    )
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id", ondelete="RESTRICT"))
    release_id: Mapped[str] = mapped_column(ForeignKey("releases.id", ondelete="RESTRICT"))
    control_state: Mapped[str] = mapped_column(String(16), default="active")
    result_state: Mapped[str] = mapped_column(String(24), default="pending")
    retry_generation: Mapped[int] = mapped_column(default=0)
    generation_started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    reason: Mapped[str | None] = mapped_column(Text)


Index(
    "uq_active_deployment",
    Deployment.device_id,
    unique=True,
    sqlite_where=Deployment.control_state == "active",
)


class CheckIn(Identified, Base):
    __tablename__ = "check_ins"
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id", ondelete="RESTRICT"))
    request_id: Mapped[str] = mapped_column(String(36))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    firmware: Mapped[Any] = mapped_column(JSONText())
    ota_slot_size: Mapped[int | None]
    battery_mv: Mapped[int | None]
    rssi: Mapped[int | None]
    reset_reason: Mapped[str | None] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(64))
    deployment_id: Mapped[str | None] = mapped_column(
        ForeignKey("deployments.id", ondelete="RESTRICT")
    )
    offer_id: Mapped[str | None] = mapped_column(String(36))


Index("ix_check_ins_device_time", CheckIn.device_id, CheckIn.received_at, CheckIn.id)
Index("ix_check_ins_retention", CheckIn.received_at, CheckIn.id)
Index("ix_check_ins_offer_id", CheckIn.offer_id)


class RequestDedup(Base):
    __tablename__ = "request_dedup"
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.id", ondelete="RESTRICT"), primary_key=True
    )
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    body_digest: Mapped[str] = mapped_column(String(64))
    response: Mapped[Any] = mapped_column(JSONText())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class Offer(Identified, Base):
    __tablename__ = "offers"
    __table_args__ = (Index("ix_offers_deployment_time", "deployment_id", "created_at", "id"),)
    deployment_id: Mapped[str] = mapped_column(ForeignKey("deployments.id", ondelete="RESTRICT"))
    check_in_id: Mapped[str | None] = mapped_column(ForeignKey("check_ins.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    manifest: Mapped[Any] = mapped_column(JSONText())
    from_firmware: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    retry_generation: Mapped[int] = mapped_column(server_default="0")


Index("ix_offers_check_in_id", Offer.check_in_id)


class Attempt(Identified, Base):
    __tablename__ = "ota_attempts"
    __table_args__ = (Index("ix_attempts_device_time", "device_id", "started_at", "id"),)
    offer_id: Mapped[str] = mapped_column(ForeignKey("offers.id", ondelete="RESTRICT"))
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id", ondelete="RESTRICT"))
    deployment_id: Mapped[str] = mapped_column(ForeignKey("deployments.id", ondelete="RESTRICT"))
    body_digest: Mapped[str] = mapped_column(String(64))
    from_firmware: Mapped[Any] = mapped_column(JSONText())
    to_firmware: Mapped[Any] = mapped_column(JSONText())
    retry_generation: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(24), default="started")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    last_activity_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    max_sequence: Mapped[int] = mapped_column(default=0)
    error_code: Mapped[str | None] = mapped_column(String(64))


Index(
    "uq_open_attempt",
    Attempt.device_id,
    unique=True,
    sqlite_where=Attempt.status.in_(["started", "image_verified"]),
)


Index("ix_attempts_offer_id", Attempt.offer_id)


class OtaEvent(Identified, Base):
    __tablename__ = "ota_events"
    __table_args__ = (
        UniqueConstraint("attempt_id", "sequence"),
        CheckConstraint("sequence > 0"),
        Index("ix_events_attempt_time", "attempt_id", "received_at", "id"),
    )
    attempt_id: Mapped[str] = mapped_column(ForeignKey("ota_attempts.id", ondelete="RESTRICT"))
    sequence: Mapped[int]
    body_digest: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    running_firmware: Mapped[Any] = mapped_column(JSONText())
    occurred_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    error_code: Mapped[str | None] = mapped_column(String(64))
    diagnostic: Mapped[str | None] = mapped_column(String(256))


class DownloadRequest(Identified, Base):
    __tablename__ = "download_requests"
    __table_args__ = (Index("ix_downloads_attempt_time", "attempt_id", "requested_at", "id"),)
    attempt_id: Mapped[str] = mapped_column(ForeignKey("ota_attempts.id", ondelete="RESTRICT"))
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    http_status: Mapped[int | None]
    bytes_sent: Mapped[int] = mapped_column(default=0)


class FirmwareObservation(Identified, Base):
    __tablename__ = "firmware_observations"
    __table_args__ = (Index("ix_observations_device_time", "device_id", "received_at", "id"),)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id", ondelete="RESTRICT"))
    check_in_id: Mapped[str | None] = mapped_column(ForeignKey("check_ins.id", ondelete="SET NULL"))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    previous_firmware: Mapped[Any] = mapped_column(JSONText())
    firmware: Mapped[Any] = mapped_column(JSONText())


Index("ix_observations_check_in_id", FirmwareObservation.check_in_id)


class AdminCredential(Base):
    __tablename__ = "admin_credentials"
    __table_args__ = (CheckConstraint("id = 1"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    username: Mapped[str] = mapped_column(String(128), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    credential_id: Mapped[int] = mapped_column(
        ForeignKey("admin_credentials.id", ondelete="RESTRICT")
    )
    csrf_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class AdminAudit(Identified, Base):
    __tablename__ = "admin_audit"
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    object_type: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[str] = mapped_column(String(128))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    change_json: Mapped[Any] = mapped_column(JSONText(), default=dict)
    reason: Mapped[str | None] = mapped_column(Text)


class MaintenanceLease(Base):
    __tablename__ = "maintenance_leases"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(36))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


class MCPChange(Identified, Base):
    """Durable human approval proposal; deduplication survives detail retention."""

    __tablename__ = "mcp_changes"
    __table_args__ = (
        UniqueConstraint(
            "principal_key", "client_key", "request_id", name="uq_mcp_changes_request"
        ),
        CheckConstraint(
            "status IN ('pending', 'applied', 'rejected', 'expired', 'stale', 'failed')",
            name="ck_mcp_changes_status",
        ),
        Index("ix_mcp_changes_status_expires_at", "status", "expires_at"),
        Index("ix_mcp_changes_created_at_id", "created_at", "id"),
        Index("ix_mcp_changes_client_status", "client_key", "status"),
    )
    principal_key: Mapped[str] = mapped_column(String(64))
    client_key: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    product: Mapped[str] = mapped_column(String(64))
    device_id: Mapped[str | None] = mapped_column(String(36))
    request_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(64))
    required_scopes: Mapped[list[str]] = mapped_column(JSONText())
    payload_json: Mapped[dict[str, Any] | None] = mapped_column(NullableJSONText())
    request_hash: Mapped[str] = mapped_column(String(64))
    precondition_hash: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    decided_by: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(NullableJSONText())
    error_code: Mapped[str | None] = mapped_column(String(64))
    trace_id: Mapped[str] = mapped_column(String(64))
