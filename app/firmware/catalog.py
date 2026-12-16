"""HTTP adapters for the protected release catalogue."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import UUID4

from app.firmware.schemas import ReleaseList, ReleaseResponse
from app.schemas import Identifier, Reason, ReleasePatch
from app.security.admin import admin_actor
from app.services import catalog, write_transaction
from app.services.catalog import get_release, release_availability, release_response

__all__ = ["add_catalog_routes", "get_release", "release_availability", "release_response"]


def add_catalog_routes(router: APIRouter) -> None:
    @router.get("/releases", response_model=ReleaseList)
    def list_releases(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        product: Identifier | None = None,
        hardware_revision: Identifier | None = None,
        state: Literal["available", "withdrawn"] | None = None,
    ):
        with request.app.state.database.session() as db:
            return catalog.list_releases(
                db,
                request.app.state.storage.firmware_dir,
                limit=limit,
                cursor=cursor,
                product=product,
                hardware_revision=hardware_revision,
                state=state,
            )

    @router.get("/releases/{release_id}", response_model=ReleaseResponse)
    def release_detail(request: Request, release_id: UUID4):
        with request.app.state.database.session() as db:
            return release_response(
                get_release(db, release_id), request.app.state.storage.firmware_dir
            )

    @router.patch("/releases/{release_id}", response_model=ReleaseResponse)
    def patch_release(request: Request, release_id: UUID4, body: ReleasePatch):
        with write_transaction(request.app.state.database) as db:
            release = catalog.patch_release(
                db,
                release_id,
                notes=body.notes,
                actor=admin_actor(db),
                now=request.app.state.clock(),
            )
        return release_response(release, request.app.state.storage.firmware_dir)

    @router.post("/releases/{release_id}/withdraw", response_model=ReleaseResponse)
    def withdraw_release(request: Request, release_id: UUID4, body: Reason):
        with write_transaction(request.app.state.database) as db:
            release = catalog.withdraw_release(
                db,
                release_id,
                reason=body.reason,
                actor=admin_actor(db),
                now=request.app.state.clock(),
            )
        return release_response(release, request.app.state.storage.firmware_dir)
