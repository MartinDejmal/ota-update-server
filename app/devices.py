"""Authenticated HTTP adapters for station administration."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import UUID4

from app.schemas import DeviceCreate, Identifier
from app.security.admin import admin_actor
from app.services import devices, write_transaction
from app.services.devices import DeviceCredentials, DeviceList, DeviceResponse


def add_device_admin_routes(router: APIRouter) -> None:
    @router.post("/devices", status_code=201, response_model=DeviceCredentials)
    def create_device(body: DeviceCreate, request: Request):
        with write_transaction(request.app.state.database) as session:
            return devices.create_device(
                session, body, actor=admin_actor(session), now=request.app.state.clock()
            )

    @router.get("/devices", response_model=DeviceList)
    def list_devices(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        product: Identifier | None = None,
        state: Literal["never_seen", "online", "offline"] | None = None,
    ):
        with request.app.state.database.session() as session:
            return devices.list_devices(
                session,
                now=request.app.state.clock(),
                limit=limit,
                cursor=cursor,
                product=product,
                state=state,
            )

    @router.get("/devices/{device_id}", response_model=DeviceResponse)
    def detail_device(device_id: UUID4, request: Request):
        with request.app.state.database.session() as session:
            return devices.detail_device(session, device_id, now=request.app.state.clock())

    @router.post("/devices/{device_id}/rotate-token", response_model=DeviceCredentials)
    def rotate_token(device_id: UUID4, request: Request):
        with write_transaction(request.app.state.database) as session:
            return devices.rotate_token(
                session, device_id, actor=admin_actor(session), now=request.app.state.clock()
            )

    @router.post("/devices/{device_id}/revoke-token", status_code=204)
    def revoke_token(device_id: UUID4, request: Request):
        with write_transaction(request.app.state.database) as session:
            devices.revoke_token(
                session, device_id, actor=admin_actor(session), now=request.app.state.clock()
            )
        return Response(status_code=204)
