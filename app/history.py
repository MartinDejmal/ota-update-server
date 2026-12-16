"""Authenticated HTTP adapter for station history."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import UUID4, AwareDatetime

from app.services.history import HistoryKind, get_history


def add_history_routes(router: APIRouter) -> None:
    @router.get("/devices/{device_id}/history")
    def history(
        device_id: UUID4,
        request: Request,
        kind: HistoryKind | None = None,
        since: AwareDatetime | None = None,
        until: AwareDatetime | None = None,
        release_id: UUID4 | None = None,
        deployment_id: UUID4 | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ):
        with request.app.state.database.session() as session:
            return get_history(
                session,
                str(device_id),
                kind=kind,
                since=since,
                until=until,
                release_id=str(release_id) if release_id else None,
                deployment_id=str(deployment_id) if deployment_id else None,
                limit=limit,
                cursor=cursor,
            )
