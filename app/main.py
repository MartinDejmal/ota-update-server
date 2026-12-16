"""Application factory. Importing this module does not touch persistent state."""

from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import APIRouter, FastAPI

from app.attempts import add_attempt_routes
from app.checkin import add_checkin_routes
from app.config import Settings
from app.db import Database
from app.deployments import add_deployment_admin_routes
from app.devices import add_device_admin_routes
from app.downloads import add_download_routes
from app.errors import install_api_contract
from app.events import add_event_routes
from app.firmware.catalog import add_catalog_routes
from app.firmware.upload import add_upload_routes
from app.health import router as health_router
from app.history import add_history_routes
from app.overview import add_overview_routes
from app.security.admin import install_admin, protected_admin_router
from app.security.pages import install_pages
from app.storage import Storage


def utc_now() -> datetime:
    return datetime.now(UTC)


def create_app(
    settings: Settings | None = None,
    *,
    clock: Callable[[], datetime] = utc_now,
    storage: Storage | None = None,
) -> FastAPI:
    configuration = settings if settings is not None else Settings()
    database = Database(configuration)
    files = storage if storage is not None else Storage(configuration.data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            database.verify_schema()
            files.initialize()
            files.verify_ready()
            if configuration.mcp_mode != "propose":
                from app.maintenance import invalidate_pending

                invalidate_pending(database, clock())
            if configuration.mcp_mode != "off":
                from app.mcp_server.gateway import gateway_lifespan

                async with gateway_lifespan(app.state):
                    yield
            else:
                yield
        finally:
            database.dispose()

    app = FastAPI(
        title="OTA Update Server",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = configuration
    app.state.database = database
    app.state.storage = files
    app.state.clock = clock
    if configuration.mcp_mode != "off":
        from app.mcp_server.gateway import MCPGateway

        app.add_middleware(MCPGateway)
    install_api_contract(app)
    app.include_router(health_router)
    install_admin(app)
    install_pages(app)
    if configuration.mcp_mode == "propose":
        from app.security.changes import install_changes

        install_changes(app)
    admin_router = protected_admin_router()
    add_upload_routes(admin_router)
    add_catalog_routes(admin_router)
    add_device_admin_routes(admin_router)
    add_history_routes(admin_router)
    add_overview_routes(admin_router)
    add_deployment_admin_routes(admin_router)
    app.include_router(admin_router)
    device_router = APIRouter(prefix="/api/v1")
    add_checkin_routes(device_router)
    add_attempt_routes(device_router)
    add_event_routes(device_router)
    add_download_routes(device_router)
    app.include_router(device_router)
    return app
