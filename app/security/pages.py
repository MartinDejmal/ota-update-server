"""Authenticated administration views. All writes go through the v1 API."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.staticfiles import StaticFiles
from pydantic import UUID4

from app.errors import APIError
from app.security.admin import require_admin, templates
from app.services.devices import device_response, get_device
from app.services.history import get_history

KINDS = {
    "check_in": "Kontakt",
    "offer": "Nabídka",
    "firmware_observation": "Změna pozorování",
    "attempt": "Zahájení pokusu",
    "download": "Přenos",
    "ota_event": "Hlášení stanice",
}
LABELS = {
    "offered": "Nabídnuto",
    "no_assignment": "Bez přiřazení",
    "assignment_cancelled": "Zrušeno",
    "release_unavailable": "Nedostupné vydání",
    "already_running": "Cílový obraz pozorován",
    "incompatible": "Nekompatibilní",
    "battery_low": "Nízké napětí",
    "battery_unknown": "Neznámé napětí",
    "attempt_active": "Pokus probíhá",
    "retry_backoff": "Čeká na další pokus",
    "attempt_result_unknown": "Výsledek neznámý",
    "release_blocked": "Vydání blokováno",
    "started": "Zahájeno",
    "image_verified": "Obraz ověřen",
    "failed": "Selhání",
    "confirmed": "Instalace potvrzena",
    "rolled_back": "Návrat k původní verzi",
    "unknown": "Výsledek neznámý",
}


def render(request: Request, name: str, active: str, **context):
    zone = request.app.state.settings.display_timezone
    tz = ZoneInfo(zone)

    def local(value: datetime | None) -> str:
        if not value:
            return "—"
        return value.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S %Z")

    return templates.TemplateResponse(
        request,
        name + ".html",
        {
            "active": active,
            "zone": zone,
            "local": local,
            "csrf_token": request.cookies.get("__Host-ota_csrf", ""),
            **context,
        },
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        },
    )


def install_pages(app: FastAPI) -> None:
    app.mount("/admin/static", StaticFiles(directory=Path(__file__).parent / "static"))
    pages = APIRouter(dependencies=[Depends(require_admin)], include_in_schema=False)

    @pages.get("/admin")
    def devices(request: Request):
        return render(request, "devices", "devices")

    @pages.get("/admin/releases")
    def releases(request: Request):
        return render(request, "releases", "releases", release_id=None)

    @pages.get("/admin/releases/{release_id}")
    def release(request: Request, release_id: UUID4):
        return render(request, "releases", "releases", release_id=str(release_id))

    @pages.get("/admin/deployments")
    def deployments(request: Request):
        return render(request, "deployments", "deployments")

    @pages.get("/admin/devices/{device_id}")
    def detail(
        request: Request,
        device_id: UUID4,
        kind: str = "",
        release_id: str = "",
        deployment_id: str = "",
        since: str = "",
        until: str = "",
        cursor: str | None = None,
    ):
        tz = ZoneInfo(request.app.state.settings.display_timezone)

        def boundary(raw: str) -> datetime | None:
            if not raw:
                return None
            try:
                dt = datetime.fromisoformat(raw)
                return dt if dt.tzinfo else dt.replace(tzinfo=tz)
            except ValueError:
                raise APIError(422, "invalid_date") from None

        if kind and kind not in KINDS:
            raise APIError(422, "invalid_kind")
        with request.app.state.database.session() as db:
            history = get_history(
                db,
                str(device_id),
                kind=kind or None,
                release_id=release_id or None,
                deployment_id=deployment_id or None,
                since=boundary(since),
                until=boundary(until),
                limit=30,
                cursor=cursor,
            )
            device = device_response(get_device(db, device_id), db, request.app.state.clock())
        query = request.query_params
        next_url = None
        if history["next_cursor"]:
            next_url = (
                "?"
                + request.url.include_query_params(cursor=history["next_cursor"]).query
                + "#history"
            )
        return render(
            request,
            "history",
            "devices",
            device=device,
            items=history["items"],
            kinds=KINDS,
            labels=LABELS,
            query=query,
            next_url=next_url,
        )

    app.include_router(pages)
