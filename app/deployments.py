"""Authenticated HTTP adapters for explicit per-device assignments."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import UUID4

from app.policy import expire_attempts
from app.schemas import DeploymentCreate, Reason
from app.security.admin import admin_actor
from app.services import deployments as service
from app.services import write_transaction
from app.services.deployments import (
    DeploymentDetail,
    DeploymentList,
    DeploymentResponse,
    assignment_check,
)


def add_deployment_admin_routes(router: APIRouter) -> None:
    @router.get("/devices/{device_id}/eligibility")
    def eligibility(request: Request, device_id: UUID4, release_id: UUID4) -> dict[str, str | None]:
        with request.app.state.database.session() as db:
            _, _, reason = assignment_check(
                db, device_id, release_id, request.app.state.storage.firmware_dir
            )
            return {"reason": reason}

    @router.post("/deployments", status_code=201, response_model=DeploymentResponse)
    def create_deployment(request: Request, body: DeploymentCreate):
        with write_transaction(request.app.state.database) as db:
            return service.create_deployment(
                db,
                admin_actor(db),
                body.device_id,
                body.release_id,
                request.app.state.storage.firmware_dir,
                request.app.state.clock(),
            )

    @router.get("/deployments", response_model=DeploymentList)
    def list_deployments(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        device_id: UUID4 | None = None,
        release_id: UUID4 | None = None,
        state: Literal["active", "cancelled", "completed"] | None = None,
    ):
        with request.app.state.database.session() as db:
            return service.list_deployments(
                db,
                limit=limit,
                cursor=cursor,
                device_id=device_id,
                release_id=release_id,
                state=state,
            )

    @router.get("/deployments/{deployment_id}", response_model=DeploymentDetail)
    def deployment_detail(request: Request, deployment_id: UUID4):
        with write_transaction(request.app.state.database) as db:
            deployment = service.get_deployment(db, deployment_id)
            settings = request.app.state.settings
            now = request.app.state.clock()
            expire_attempts(db, deployment.device_id, settings, now)
            return service.deployment_detail(db, deployment_id, settings, now)

    @router.post("/deployments/{deployment_id}/retry", response_model=DeploymentResponse)
    def retry_deployment(request: Request, deployment_id: UUID4, body: Reason):
        with write_transaction(request.app.state.database) as db:
            return service.retry_deployment(
                db,
                admin_actor(db),
                deployment_id,
                body.reason,
                request.app.state.settings,
                request.app.state.clock(),
            )

    @router.post("/deployments/{deployment_id}/cancel", response_model=DeploymentResponse)
    def cancel_deployment(request: Request, deployment_id: UUID4, body: Reason):
        with write_transaction(request.app.state.database) as db:
            return service.cancel_deployment(
                db, admin_actor(db), deployment_id, body.reason, request.app.state.clock()
            )
