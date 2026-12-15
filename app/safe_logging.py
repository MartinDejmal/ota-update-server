"""Allowlisted JSON logging: never serialize messages, arguments or exception text."""

import json
import logging
from datetime import UTC, datetime
from uuid import UUID


def safe_uuid(value: object) -> str | None:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


class SafeJSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        result = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": "server_error" if record.levelno >= logging.ERROR else "server_event",
        }
        summary = getattr(record, "request_summary", None)
        if record.name == "ota.access" and isinstance(summary, dict):
            result.update(summary)
        # Do not call getMessage()/formatException(): third-party messages may contain
        # request targets, credentials, SQL parameters or arbitrary exception content.
        return json.dumps(result, separators=(",", ":"), ensure_ascii=True)


def logging_config() -> dict:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"safe": {"()": "app.safe_logging.SafeJSONFormatter"}},
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "safe",
                "stream": "ext://sys.stdout",
            }
        },
        "root": {"handlers": ["console"], "level": "INFO"},
        "loggers": {
            name: {"handlers": [], "propagate": True, "level": "INFO"}
            for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "ota.access")
        },
    }
