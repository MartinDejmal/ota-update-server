"""Shared v1 input and output contracts."""

from typing import Annotated, Literal

from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Build = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
Positive = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Firmware(Input):
    build: Build
    sha256: Hash
    version: Annotated[str, Field(max_length=64)] | None = None


class Event(Input):
    event_id: UUID4
    attempt_id: UUID4
    sequence: Positive
    status: Literal["image_verified", "confirmed", "failed", "rolled_back"]
    running_firmware: Firmware
    occurred_at: AwareDatetime | None = None
    error_code: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    diagnostic: Annotated[str, Field(max_length=256)] | None = None

    @model_validator(mode="after")
    def failure_has_code(self) -> "Event":
        if self.status == "failed" and self.error_code is None:
            raise ValueError("failed requires error_code")
        return self


class CheckInIn(Input):
    request_id: UUID4
    firmware: Firmware
    ota_slot_size: Positive
    events: Annotated[list[Event], Field(max_length=16)]
    battery_mv: Annotated[int, Field(strict=True, ge=0, le=20000)] | None = None
    rssi: Annotated[int, Field(strict=True, ge=-127, le=0)] | None = None
    reset_reason: Annotated[str, Field(max_length=64)] | None = None


class StartAttempt(Input):
    attempt_id: UUID4
    offer_id: UUID4
    from_firmware: Firmware


class EventBatch(Input):
    events: Annotated[list[Event], Field(min_length=1, max_length=16)]


class Compatibility(Input):
    product: Identifier
    hardware_revision: Identifier
    chip: Identifier
    ota_layout: Identifier
    signing_profile: Identifier


class DeviceCreate(Compatibility):
    name: Annotated[str, Field(min_length=1, max_length=128)]
    min_ota_battery_mv: Annotated[int, Field(strict=True, ge=0, le=20000)] | None = None


class ReleaseMetadata(Compatibility):
    build: Build
    version: Annotated[str, Field(min_length=1, max_length=64)]
    notes: Annotated[str, Field(max_length=4096)] = ""


class DeploymentCreate(Input):
    device_id: UUID4
    release_id: UUID4


class Reason(Input):
    reason: Annotated[str, Field(min_length=1, max_length=256)]


class ReleasePatch(Input):
    notes: Annotated[str, Field(max_length=4096)]


class Manifest(Compatibility):
    offer_id: UUID4
    deployment_id: UUID4
    release_id: UUID4
    build: Build
    version: str
    size: Positive
    sha256: Hash
    url: str
    offer_expires_at: AwareDatetime


class CheckInResponse(BaseModel):
    request_id: UUID4
    server_time: AwareDatetime
    accepted_event_ids: list[UUID4]
    decision: Literal[
        "no_assignment",
        "offered",
        "already_running",
        "release_unavailable",
        "incompatible",
        "battery_low",
        "battery_unknown",
        "retry_backoff",
        "attempt_active",
        "attempt_result_unknown",
        "release_blocked",
        "assignment_cancelled",
    ]
    ota: Manifest | None


class ErrorDetail(BaseModel):
    code: str
    message: str
    trace_id: UUID4


class ErrorResponse(BaseModel):
    error: ErrorDetail
