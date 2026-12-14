from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


class ReleaseResponse(BaseModel):
    id: str
    product: str
    hardware_revision: str
    chip: str
    ota_layout: str
    signing_profile: str
    build: int
    version: str
    size: int
    notes: str
    state: Literal["available", "withdrawn"]
    created_at: datetime
    withdrawn_at: datetime | None
    sha256: str
    availability: Literal[
        "available",
        "withdrawn",
        "missing",
        "invalid",
        "unreadable",
        "size_mismatch",
        "sha256_mismatch",
        "unsafe_path",
    ]
    available: bool
    image_metadata: dict[str, Any] | None
    integrity_status: str = "unchecked"
    integrity_checked_at: datetime | None = None
    integrity_reason: str | None = None


class ReleaseList(BaseModel):
    items: list[ReleaseResponse]
    next_cursor: str | None
