"""Sanitized API errors and bounded JSON request bodies."""

from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

JSON_LIMIT = 32768
MCP_REQUEST_LIMIT = 64 * 1024
MCP_RESPONSE_LIMIT = 128 * 1024


class APIError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str = "Request could not be completed.",
        headers: dict[str, str] | None = None,
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}


def error_response(
    status: int, code: str, trace: str, message: str = "Request could not be completed."
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "trace_id": trace}},
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Trace-ID": trace},
    )


class ContractMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        trace = scope.setdefault("state", {}).get("trace_id") or str(uuid4())
        scope.setdefault("state", {})["trace_id"] = trace
        headers = dict(scope.get("headers", []))
        path = scope.get("path", "")
        downstream_receive: Receive
        # Multipart upload and form authentication have separate size limits.
        json_request = (
            path.startswith("/api/v1")
            and scope["method"] in {"POST", "PUT", "PATCH"}
            and not path.endswith("/releases")
        )
        if json_request:
            media_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
            data = bytearray()
            while True:
                part = await receive()
                if part["type"] == "http.disconnect":
                    return
                chunk = part.get("body", b"")
                if len(data) + len(chunk) > JSON_LIMIT:
                    await error_response(413, "request_too_large", trace)(scope, receive, send)
                    return
                data.extend(chunk)
                if not part.get("more_body", False):
                    break
            if (
                data or path in {"/api/v1/check-in", "/api/v1/attempts", "/api/v1/ota-events"}
            ) and media_type != b"application/json":
                await error_response(415, "unsupported_media_type", trace)(scope, receive, send)
                return
            delivered = False

            async def replay() -> Message:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(data), "more_body": False}
                return await receive()

            downstream_receive = replay
        else:
            downstream_receive = receive
        started = False

        async def with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                response_headers = list(message.get("headers", []))
                response_headers = [
                    (k, v) for k, v in response_headers if k.lower() != b"x-trace-id"
                ]
                response_headers.append((b"x-trace-id", trace.encode()))
                if any(
                    k.lower() == b"content-type" and b"application/json" in v
                    for k, v in response_headers
                ):
                    response_headers = [
                        (k, v) for k, v in response_headers if k.lower() != b"cache-control"
                    ]
                    response_headers.append((b"cache-control", b"no-store"))
                message["headers"] = response_headers
            await send(message)

        try:
            await self.app(scope, downstream_receive, with_headers)
        except Exception:
            if started:
                raise
            await error_response(500, "internal_error", trace)(scope, receive, send)


def install_api_contract(app: FastAPI) -> None:
    from app.traffic import TrafficMiddleware

    app.add_middleware(ContractMiddleware)
    app.add_middleware(TrafficMiddleware, settings=app.state.settings)

    @app.exception_handler(APIError)
    async def domain_error(request: Request, exc: APIError) -> Response:
        if request.url.path.startswith("/admin") and "text/html" in request.headers.get(
            "accept", ""
        ):
            from app.security.admin import templates

            return templates.TemplateResponse(
                request,
                "error.html",
                {"code": exc.code, "status": exc.status_code},
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store", **exc.headers},
            )
        response = error_response(exc.status_code, exc.code, request.state.trace_id, exc.message)
        response.headers.update(exc.headers)
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        codes = {
            401: "authentication_required",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
            413: "request_too_large",
            415: "unsupported_media_type",
            429: "rate_limited",
            503: "unavailable",
        }
        response = error_response(
            exc.status_code, codes.get(exc.status_code, "request_error"), request.state.trace_id
        )
        for key in ("Retry-After", "WWW-Authenticate"):
            if exc.headers and key in exc.headers:
                response.headers[key] = exc.headers[key]
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        malformed = any(e["type"] == "json_invalid" for e in exc.errors())
        return error_response(
            400 if malformed else 422,
            "invalid_json" if malformed else "validation_error",
            request.state.trace_id,
        )

    @app.exception_handler(OperationalError)
    @app.exception_handler(OSError)
    async def unavailable(request: Request, exc: Exception) -> JSONResponse:
        return error_response(503, "unavailable", request.state.trace_id)
