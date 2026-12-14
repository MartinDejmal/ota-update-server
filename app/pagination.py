"""Bounded, versioned keyset cursors for descending time and UUID order."""

import base64
import json
from datetime import UTC, datetime
from uuid import UUID

from app.errors import APIError


def encode_cursor(created_at: datetime, identifier: str) -> str:
    raw = json.dumps([1, created_at.isoformat(), identifier], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        if len(cursor) > 512:
            raise ValueError
        data = json.loads(
            base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        if not isinstance(data, list) or len(data) != 3 or data[0] != 1:
            raise ValueError
        if not isinstance(data[1], str) or not isinstance(data[2], str):
            raise TypeError
        timestamp = datetime.fromisoformat(data[1])
        identifier = UUID(data[2])
        if timestamp.tzinfo is None or identifier.version != 4 or str(identifier) != data[2]:
            raise ValueError
        return timestamp.astimezone(UTC), data[2]
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise APIError(422, "invalid_cursor") from None
