"""Administrator sessions, CSRF checks and protected router installation."""

import hashlib
import secrets
from datetime import timedelta
from pathlib import Path
from threading import RLock
from typing import Annotated
from urllib.parse import parse_qs

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.db.models import AdminCredential, AdminSession
from app.errors import APIError
from app.services import Actor

COOKIE = "__Host-ota_session"
LOGIN_COOKIE = "__Host-ota_login"
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
hasher = PasswordHasher()
DUMMY_HASH = hasher.hash("unrelated-dummy-verification-password")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def bounded_form(request: Request):
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise APIError(415, "unsupported_media_type")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise APIError(413, "request_too_large")
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), max_num_fields=4, keep_blank_values=True)
    except (ValueError, UnicodeError) as exc:
        raise APIError(400, "invalid_form") from exc
    if any(len(values) != 1 for values in fields.values()):
        raise APIError(400, "invalid_form")
    return {key: values[0] for key, values in fields.items()}


def admin_actor(db: Session) -> Actor:
    """Resolve the single administrator after the router has verified the session."""
    credential = db.get(AdminCredential, 1)
    if credential is None:
        raise APIError(401, "authentication_required")
    return Actor(name=credential.username)


def require_admin(request: Request) -> AdminSession:
    token = request.cookies.get(COOKIE, "")
    with request.app.state.database.session() as db:
        session = db.get(AdminSession, digest(token))
        if not session or session.expires_at <= request.app.state.clock():
            raise APIError(401, "authentication_required")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf = request.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(session.csrf_digest, digest(csrf)):
                raise APIError(403, "csrf_invalid")
        return session


async def require_admin_form(request: Request) -> AdminSession:
    # Forms carry their synchronizer token in the body.
    token = request.cookies.get(COOKIE, "")
    with request.app.state.database.session() as db:
        session = db.get(AdminSession, digest(token))
        if not session or session.expires_at <= request.app.state.clock():
            raise APIError(401, "authentication_required")
        form = await bounded_form(request)
        if not secrets.compare_digest(session.csrf_digest, digest(str(form.get("csrf_token", "")))):
            raise APIError(403, "csrf_invalid")
        return session


def install_admin(app: FastAPI) -> None:
    # Shared per-process state is suitable for the single-worker deployment.
    app.state.login_failures = {}
    app.state.login_tokens = {}
    app.state.login_lock = RLock()

    @app.get("/admin/login", include_in_schema=False)
    def login_page(request: Request):
        token = secrets.token_urlsafe(32)
        now = app.state.clock()
        with app.state.login_lock:
            tokens = app.state.login_tokens
            app.state.login_tokens = {key: expiry for key, expiry in tokens.items() if expiry > now}
            if len(app.state.login_tokens) >= 1000:
                raise APIError(429, "rate_limited", headers={"Retry-After": "300"})
            app.state.login_tokens[digest(token)] = now + timedelta(minutes=5)
        response = templates.TemplateResponse(request, "login.html", {"csrf_token": token})
        response.set_cookie(
            LOGIN_COOKIE, token, secure=True, httponly=True, samesite="lax", max_age=300
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/admin/login", include_in_schema=False)
    async def login(request: Request):
        form = await bounded_form(request)
        return await run_in_threadpool(process_login, request, form)

    def process_login(request: Request, form: dict[str, str]):
        if not app.state.login_lock.acquire(blocking=False):
            raise APIError(429, "rate_limited", headers={"Retry-After": "1"})
        try:
            return locked_login(request, form)
        finally:
            app.state.login_lock.release()

    def locked_login(request: Request, form: dict[str, str]):
        csrf = str(form.get("csrf_token", ""))
        expiry = app.state.login_tokens.pop(digest(csrf), None)
        now = app.state.clock()
        if (
            not csrf
            or not secrets.compare_digest(
                digest(csrf), digest(request.cookies.get(LOGIN_COOKIE, ""))
            )
            or not expiry
            or expiry <= now
        ):
            raise APIError(403, "csrf_invalid")
        host = "administrator"
        window = app.state.settings.admin_login_window_seconds
        failures = app.state.login_failures
        failures[host] = [t for t in failures.get(host, []) if (now - t).total_seconds() < window]
        if len(failures[host]) >= app.state.settings.admin_login_limit:
            raise APIError(429, "rate_limited", headers={"Retry-After": str(window)})
        with app.state.database.session() as db:
            credential = db.get(AdminCredential, 1)
            valid: bool
            try:
                valid = hasher.verify(
                    credential.password_hash if credential else DUMMY_HASH,
                    str(form.get("password", "")),
                )
            except VerificationError:
                valid = False
            if not valid or not credential or str(form.get("username", "")) != credential.username:
                failures[host].append(now)
                raise APIError(401, "invalid_credentials")
            verified_hash = credential.password_hash
            db.rollback()
            db.execute(text("BEGIN IMMEDIATE"))
            db.expire_all()
            credential = db.get(AdminCredential, 1)
            if not credential or credential.password_hash != verified_hash:
                raise APIError(401, "invalid_credentials")
            failures.pop(host, None)
            old = request.cookies.get(COOKIE)
            if old:
                db.execute(delete(AdminSession).where(AdminSession.id == digest(old)))
            token = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(32)
            ttl = app.state.settings.admin_session_ttl_seconds
            db.add(
                AdminSession(
                    id=digest(token),
                    credential_id=credential.id,
                    csrf_digest=digest(csrf),
                    created_at=now,
                    expires_at=now + timedelta(seconds=ttl),
                )
            )
            db.commit()
        response = RedirectResponse("/admin", status_code=303)
        response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="lax", max_age=ttl)
        response.set_cookie(
            "__Host-ota_csrf", csrf, secure=True, httponly=True, samesite="lax", max_age=ttl
        )
        response.delete_cookie(LOGIN_COOKIE, secure=True)
        return response

    @app.post("/admin/logout", include_in_schema=False)
    async def logout(
        request: Request, session: Annotated[AdminSession, Depends(require_admin_form)]
    ):
        with app.state.database.session() as db:
            db.execute(delete(AdminSession).where(AdminSession.id == session.id))
            db.commit()
        response = RedirectResponse("/admin/login", status_code=303)
        for name in (COOKIE, "__Host-ota_csrf"):
            response.delete_cookie(name, secure=True)
        return response

    @app.get(
        "/api/v1/admin/openapi.json", dependencies=[Depends(require_admin)], include_in_schema=False
    )
    def admin_openapi():
        return app.openapi()


def protected_admin_router() -> APIRouter:
    """Populate this router before including it to secure future admin operations."""
    return APIRouter(prefix="/api/v1/admin", dependencies=[Depends(require_admin)])
