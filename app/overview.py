"""Authenticated HTTP adapter for operational counters."""

from fastapi import APIRouter, Request

from app.services.overview import get_overview

__all__ = ["add_overview_routes", "get_overview"]


def add_overview_routes(router: APIRouter) -> None:
    @router.get("/overview")
    def overview(request: Request) -> dict[str, int]:
        with request.app.state.database.session() as db:
            return get_overview(
                db,
                now=request.app.state.clock(),
                directory=request.app.state.storage.firmware_dir,
            )
