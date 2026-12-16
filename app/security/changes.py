"""Human review of MCP proposals, with decisions behind the admin boundary."""

import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from pydantic import UUID4, BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select

from app.db.models import AdminSession, MCPChange
from app.errors import APIError
from app.pagination import decode_cursor, encode_cursor
from app.security.admin import COOKIE, admin_actor, digest, protected_admin_router, require_admin
from app.security.pages import render
from app.services import write_transaction
from app.services.changes import decide, effective_status


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=256)


def install_changes(app: FastAPI) -> None:
    pages = APIRouter(dependencies=[Depends(require_admin)], include_in_schema=False)
    commands = protected_admin_router()

    def enabled(request: Request) -> None:
        if request.app.state.settings.mcp_mode != "propose":
            raise APIError(404, "not_found")

    @pages.get("/admin/changes")
    def changes(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ):
        enabled(request)
        query = select(MCPChange)
        if cursor:
            timestamp, identifier = decode_cursor(cursor)
            query = query.where(
                or_(
                    MCPChange.created_at < timestamp,
                    and_(MCPChange.created_at == timestamp, MCPChange.id < identifier),
                )
            )
        with app.state.database.session() as db:
            rows = list(
                db.scalars(
                    query.order_by(MCPChange.created_at.desc(), MCPChange.id.desc()).limit(
                        limit + 1
                    )
                )
            )
            visible = rows[:limit]
            now = app.state.clock()
            items = [
                {
                    "id": row.id,
                    "action": row.action,
                    "created_at": row.created_at,
                    "status": effective_status(row, now),
                }
                for row in visible
            ]
            next_url = None
            if len(rows) > limit:
                last = visible[-1]
                next_url = (
                    "?"
                    + request.url.include_query_params(
                        cursor=encode_cursor(last.created_at, last.id)
                    ).query
                )
        return render(request, "changes", "changes", items=items, next_url=next_url)

    @pages.get("/admin/changes/{change_id}")
    def detail(request: Request, change_id: UUID4):
        enabled(request)
        with app.state.database.session() as db:
            change = db.get(MCPChange, str(change_id))
            if change is None:
                raise APIError(404, "not_found")
            payload = change.payload_json or {}
            # Render only the documented impact fields, never internal fingerprints.
            fields = (
                "name",
                "product",
                "hardware_revision",
                "chip",
                "ota_layout",
                "signing_profile",
                "min_ota_battery_mv",
                "device_id",
            )
            impact = {key: payload[key] for key in fields if key in payload}
            snapshot = payload.get("_snapshot")
            if isinstance(snapshot, dict):
                for key in ("name", "product", "deployment_id"):
                    if key in snapshot:
                        impact[key] = snapshot[key]
            return render(
                request,
                "change",
                "changes",
                change=change,
                impact=impact,
                status=effective_status(change, app.state.clock()),
            )

    def decision(request: Request, change_id: UUID4, body: Decision, approve: bool):
        from app.mcp_server.changes import authorized

        reason = body.reason.strip() if body.reason else None
        if not approve and not reason:
            raise APIError(422, "reason_required")
        with write_transaction(app.state.database) as db:
            enabled(request)
            session = db.get(AdminSession, digest(request.cookies.get(COOKIE, "")))
            if session is None:
                raise APIError(401, "authentication_required")
            if not secrets.compare_digest(
                session.csrf_digest, digest(request.headers.get("X-CSRF-Token", ""))
            ):
                raise APIError(403, "csrf_invalid")
            now = app.state.clock()
            if session.expires_at <= now:
                raise APIError(401, "authentication_required")
            change = decide(
                db,
                str(change_id),
                actor=admin_actor(db),
                approve=approve,
                reason=reason,
                now=now,
                authorized=lambda row: authorized(row, request.app.state),
            )
            result = {"id": change.id, "status": change.status}
            error = change.error_code
        # Terminal status and audit must survive an HTTP conflict response.
        if error:
            raise APIError(409, error)
        return result

    @commands.post("/changes/{change_id}/approve")
    def approve(request: Request, change_id: UUID4, body: Decision):
        return decision(request, change_id, body, True)

    @commands.post("/changes/{change_id}/reject")
    def reject(request: Request, change_id: UUID4, body: Decision):
        return decision(request, change_id, body, False)

    app.include_router(pages)
    app.include_router(commands)
