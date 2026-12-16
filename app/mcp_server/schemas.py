"""Bounded MCP contracts; text fields are untrusted application data."""

from typing import Annotated, Literal

from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.policy import Block
from app.schemas import Hash, Identifier
from app.services.history import HistoryKind


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Model):
    pass


class Page(Model):
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 20
    cursor: Annotated[str, Field(min_length=1, max_length=2048)] | None = None


ContactState = Literal["never_seen", "online", "offline"]
ControlState = Literal["active", "cancelled", "completed"]
ResultState = Literal[
    "pending",
    "offered",
    "started",
    "image_verified",
    "confirmed",
    "failed",
    "rolled_back",
    "unknown",
]
ReleaseState = Literal["available", "withdrawn"]
Availability = Literal[
    "available",
    "withdrawn",
    "missing",
    "invalid",
    "unreadable",
    "size_mismatch",
    "sha256_mismatch",
    "unsafe_path",
]
Integrity = Literal[
    "unchecked", "ok", "missing", "unreadable", "size_mismatch", "sha256_mismatch", "unsafe_path"
]


class DevicesInput(Page):
    product: Identifier | None = None
    state: ContactState | None = None


class DeviceInput(Model):
    device_id: UUID4


class HistoryInput(Page):
    device_id: UUID4
    kind: HistoryKind | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    release_id: UUID4 | None = None
    deployment_id: UUID4 | None = None

    @model_validator(mode="after")
    def ordered(self) -> "HistoryInput":
        if self.since and self.until and self.since > self.until:
            raise ValueError("since must precede until")
        return self


class ReleasesInput(Page):
    product: Identifier | None = None
    hardware_revision: Identifier | None = None
    state: ReleaseState | None = None


class ReleaseInput(Model):
    release_id: UUID4


class DeploymentsInput(Page):
    device_id: UUID4 | None = None
    release_id: UUID4 | None = None
    state: ControlState | None = None


class DeploymentInput(Model):
    deployment_id: UUID4


class DeploymentCheckInput(Model):
    device_id: UUID4
    release_id: UUID4


AssignmentReason = Literal[
    "active_deployment_exists", "release_unavailable", "incompatible", "already_running"
]


class DeploymentCheckOutput(Model):
    allowed: bool
    reason: AssignmentReason | Literal["credentials_inactive", "ota_slot_size_unknown"] | None
    web_reason: AssignmentReason | None
    credentials_active: bool
    ota_slot_size: int | None
    device_id: UUID4
    release_id: UUID4
    current_build: int | None
    current_sha256: Hash | None
    target_build: int
    target_sha256: Hash
    size: int
    product: str
    hardware_revision: str
    chip: str
    ota_layout: str
    signing_profile: str


class Firmware(Model):
    build: int
    sha256: Hash | None = None
    version: str | None = None


class ConfirmedFirmware(Firmware):
    release_id: UUID4
    confirmed_at: AwareDatetime | None


class DeviceSummary(Model):
    id: UUID4
    name: str
    product: str
    last_seen_at: AwareDatetime | None
    contact_state: ContactState
    credentials_active: bool
    observed_firmware: Firmware | None


class DeviceDetail(DeviceSummary):
    hardware_revision: str
    chip: str
    ota_layout: str
    signing_profile: str
    min_ota_battery_mv: int | None
    created_at: AwareDatetime
    battery_mv: int | None
    rssi: int | None
    ota_slot_size: int | None
    last_confirmed_firmware: ConfirmedFirmware | None


class ReleaseSummary(Model):
    id: UUID4
    product: str
    hardware_revision: str
    build: int
    version: str
    size: int
    state: ReleaseState
    availability: Availability
    available: bool


class ReleaseDetail(ReleaseSummary):
    chip: str
    ota_layout: str
    signing_profile: str
    sha256: Hash
    notes: str
    notes_truncated: bool
    created_at: AwareDatetime
    withdrawn_at: AwareDatetime | None
    integrity_status: Integrity
    integrity_checked_at: AwareDatetime | None


class DeploymentSummary(Model):
    id: UUID4
    device_id: UUID4
    release_id: UUID4
    control_state: ControlState
    result_state: ResultState
    retry_generation: int
    generation_started_at: AwareDatetime
    created_at: AwareDatetime
    cancelled_at: AwareDatetime | None
    confirmed_at: AwareDatetime | None


class DeploymentDetail(DeploymentSummary):
    retry_block: Block | None
    next_retry_at: AwareDatetime | None
    observed_at: AwareDatetime
    timeout_due: bool


class HistoryItem(Model):
    id: str
    source_id: UUID4
    kind: HistoryKind
    device_id: UUID4
    server_time: AwareDatetime
    occurred_at: AwareDatetime | None
    deployment_id: UUID4 | None
    release_id: UUID4 | None
    offer_id: UUID4 | None
    attempt_id: UUID4 | None
    check_in_id: UUID4 | None
    from_firmware: Firmware | None
    to_firmware: Firmware | None
    running_firmware: Firmware | None
    status: (
        Literal[
            "started",
            "image_verified",
            "confirmed",
            "failed",
            "rolled_back",
            "unknown",
            "offered",
            "observed",
            "download_requested",
        ]
        | None
    )
    error_code: str | None
    decision: str | None


class DevicesOutput(Model):
    items: list[DeviceSummary]
    next_cursor: str | None


class ReleasesOutput(Model):
    items: list[ReleaseSummary]
    next_cursor: str | None


class DeploymentsOutput(Model):
    items: list[DeploymentSummary]
    next_cursor: str | None


class HistoryOutput(Model):
    items: list[HistoryItem]
    next_cursor: str | None


class OverviewOutput(Model):
    offline: int
    unknown: int
    failed: int
    rolled_back: int
    unavailable: int
