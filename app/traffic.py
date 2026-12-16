"""Bounded per-client traffic budgets and sanitized request summaries."""

import logging
import math
import time
from collections import OrderedDict
from threading import Lock
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.safe_logging import safe_uuid

logger = logging.getLogger("ota.access")
MCP_PATHS = ("/mcp", "/.well-known/oauth-protected-resource/mcp")
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


class RateLimiter:
    """Fixed windows with independent check-in, probe and general budgets."""

    def __init__(self, settings: Settings, clock=time.monotonic):
        self.settings = settings
        self.clock = clock
        self.budgets: dict[str, OrderedDict[str, tuple[float, int]]] = {
            category: OrderedDict()
            for category in ("general", "checkin", "probe", "mcp", "mcp_subject")
        }
        self.lock = Lock()

    def retry_after(self, host: str, category: str) -> int | None:
        now = self.clock()
        with self.lock:
            entries = self.budgets[category]
            while entries and next(iter(entries.values()))[0] <= now:
                entries.popitem(last=False)
            key = host
            entry = entries.get(key)
            if entry is None:
                if len(entries) >= self.settings.max_rate_limit_clients:
                    return max(1, math.ceil(next(iter(entries.values()))[0] - now))
                window = (
                    60 if category == "mcp_subject" else self.settings.request_rate_window_seconds
                )
                entry = (now + window, 0)
            expires, count = entry
            limit = (
                self.settings.checkin_rate_limit
                if category == "checkin"
                else self.settings.request_rate_limit
            )
            if category == "mcp_subject":
                limit = 30
            if count >= limit:
                return max(1, math.ceil(expires - now))
            entries[key] = (expires, count + 1)
            return None


class TrafficMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings):
        self.app = app
        self.limiter = RateLimiter(settings)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from app.errors import error_response

        state = scope.setdefault("state", {})
        state["trace_id"] = str(uuid4())
        start = time.monotonic()
        status = 500
        path = scope.get("path", "")
        category = (
            "checkin"
            if path == "/api/v1/check-in"
            else "probe"
            if path in {"/health/live", "/health/ready"}
            else "general"
        )
        if self.limiter.settings.mcp_mode == "read" and path in MCP_PATHS:
            category = "mcp"
        host = (scope.get("client") or ("unknown", 0))[0]

        async def tracked_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            retry = self.limiter.retry_after(host, category)
            if retry is not None:
                response = error_response(429, "rate_limited", state["trace_id"])
                response.headers["Retry-After"] = str(retry)
                await response(scope, receive, tracked_send)
            else:
                await self.app(scope, receive, tracked_send)
        except BaseException:
            status = 500
            raise
        finally:
            route = scope.get("route")
            # route.path is a developer-authored template, never the incoming target.
            summary = {
                "event": "request",
                "trace_id": state["trace_id"],
                "method": scope.get("method") if scope.get("method") in METHODS else "OTHER",
                "path": path if category == "mcp" else getattr(route, "path", "<unmatched>"),
                "status": status,
                "latency_ms": round((time.monotonic() - start) * 1000, 3),
            }
            for name in ("device_id", "attempt_id", "release_id", "deployment_id"):
                value = safe_uuid(state.get(name))
                if value is not None:
                    summary[name] = value
            attempt_ids = [
                value
                for item in state.get("attempt_ids", [])[:64]
                if (value := safe_uuid(item)) is not None
            ]
            if attempt_ids:
                summary["attempt_ids"] = list(dict.fromkeys(attempt_ids))
            logger.info("request", extra={"request_summary": summary})
