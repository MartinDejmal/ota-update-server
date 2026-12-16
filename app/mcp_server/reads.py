"""Pure MCP reads with SQL visibility, scoped authenticated cursors and bounded DTOs."""

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, or_, select

from app.db.models import Deployment, Device, Release
from app.errors import APIError
from app.mcp_server import schemas as s
from app.mcp_server.context import Principal
from app.pagination import decode_cursor, encode_cursor
from app.services import catalog, deployment_check, deployments, devices, history, overview

TOOLS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "ota_overview": (s.Empty, s.OverviewOutput),
    "ota_devices_list": (s.DevicesInput, s.DevicesOutput),
    "ota_device_get": (s.DeviceInput, s.DeviceDetail),
    "ota_device_history": (s.HistoryInput, s.HistoryOutput),
    "ota_releases_list": (s.ReleasesInput, s.ReleasesOutput),
    "ota_release_get": (s.ReleaseInput, s.ReleaseDetail),
    "ota_deployments_list": (s.DeploymentsInput, s.DeploymentsOutput),
    "ota_deployment_get": (s.DeploymentInput, s.DeploymentDetail),
    "ota_deployment_check": (s.DeploymentCheckInput, s.DeploymentCheckOutput),
}
_CURSOR_KEY = secrets.token_bytes(32)
# The transport duplicates these data into text and structuredContent. Leave room
# for JSON escaping and envelope overhead below the 128 KiB response ceiling.
_MAX_PAGE_BYTES = 40 * 1024


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def _binding(name: str, arguments: dict, principal: Principal) -> str:
    identity = {
        "subject": principal.subject,
        "client_id": principal.client_id,
        "scopes": sorted(principal.scopes),
        "products": sorted(principal.products) if principal.products is not None else None,
        "devices": sorted(principal.device_ids) if principal.device_ids is not None else None,
        "tool": name,
        "filters": {k: v for k, v in arguments.items() if k not in {"cursor", "limit"}},
    }
    return hashlib.sha256(_json(identity)).hexdigest()


def _wrap(position: str, binding: str) -> str:
    body = _json([1, binding, position])
    return (
        base64.urlsafe_b64encode(body + hmac.digest(_CURSOR_KEY, body, "sha256"))
        .decode()
        .rstrip("=")
    )


def _unwrap(cursor: str | None, binding: str) -> str | None:
    if cursor is None:
        return None
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != cursor:
            raise ValueError
        body, signature = raw[:-32], raw[-32:]
        if not hmac.compare_digest(signature, hmac.digest(_CURSOR_KEY, body, "sha256")):
            raise ValueError
        version, scope, position = json.loads(body)
        if version != 1 or scope != binding or not isinstance(position, str):
            raise ValueError
        return position
    except (ValueError, TypeError, RecursionError):
        raise APIError(422, "invalid_cursor") from None


def _device_query(principal: Principal):
    query = select(Device)
    if principal.products is not None:
        query = query.where(Device.product.in_(principal.products))
    if principal.device_ids is not None:
        query = query.where(Device.id.in_(principal.device_ids))
    return query


def _release_query(principal: Principal):
    query = select(Release)
    if principal.products is not None:
        query = query.where(Release.product.in_(principal.products))
    return query


def _deployment_query(principal: Principal):
    return select(Deployment).where(
        Deployment.device_id.in_(_device_query(principal).with_only_columns(Device.id)),
        Deployment.release_id.in_(_release_query(principal).with_only_columns(Release.id)),
    )


def _get(db: Any, query: Any, column: Any, identifier: Any) -> Any:
    row = db.scalar(query.where(column == str(identifier)))
    if row is None:
        raise APIError(404, "not_found")
    return row


def _project(model: type[BaseModel], data: dict) -> dict:
    return model.model_validate(
        {k: v for k, v in data.items() if k in model.model_fields}
    ).model_dump(mode="json")


def _device(db: Any, row: Device, now: datetime, principal: Principal, detail: bool) -> dict:
    data = devices.device_response(row, db, now)
    confirmed_id = row.last_confirmed_release_id
    if (
        confirmed_id
        and db.scalar(_release_query(principal).where(Release.id == confirmed_id)) is None
    ):
        data["last_confirmed_firmware"] = None
    return _project(s.DeviceDetail if detail else s.DeviceSummary, data)


def _page(items: list[dict], positions: list[str], more: bool, binding: str) -> dict:
    count = len(items)
    while count:
        result = {
            "items": items[:count],
            "next_cursor": _wrap(positions[count - 1], binding)
            if more or count < len(items)
            else None,
        }
        if len(_json(result)) <= _MAX_PAGE_BYTES:
            return result
        count -= 1
    if items:
        raise APIError(503, "response_too_large")
    return {"items": [], "next_cursor": None}


def execute(name: str, arguments: dict, principal: Principal, state: Any) -> dict:
    """Use a fresh session; never commit, flush, expire attempts or audit a read."""
    input_model, output_model = TOOLS[name]
    body = input_model.model_validate_json(_json(arguments), strict=True)
    args = body.model_dump(mode="json")
    binding = _binding(name, args, principal)
    cursor = _unwrap(args.get("cursor"), binding)
    now = state.clock()
    directory = state.storage.firmware_dir
    result: dict[str, Any]
    with state.database.session() as db:
        if name == "ota_overview":
            if principal.products is not None or principal.device_ids is not None:
                raise APIError(403, "insufficient_scope")
            result = overview.get_overview(db, now=now, directory=directory)
        elif name == "ota_device_get":
            row = _get(db, _device_query(principal), Device.id, args["device_id"])
            result = _device(db, row, now, principal, True)
        elif name == "ota_release_get":
            row = _get(db, _release_query(principal), Release.id, args["release_id"])
            data = catalog.release_response(row, directory)
            data["notes_truncated"] = len(data["notes"]) > 4096
            data["notes"] = data["notes"][:4096]
            result = _project(s.ReleaseDetail, data)
        elif name == "ota_deployment_check":
            _get(db, _device_query(principal), Device.id, args["device_id"])
            _get(db, _release_query(principal), Release.id, args["release_id"])
            result = deployment_check.check(db, args["device_id"], args["release_id"], directory)
        elif name == "ota_deployment_get":
            row = _get(db, _deployment_query(principal), Deployment.id, args["deployment_id"])
            data = deployments.deployment_detail(db, row.id, state.settings, now).model_dump()
            result = _project(s.DeploymentDetail, data)
        elif name == "ota_device_history":
            _get(db, _device_query(principal), Device.id, args["device_id"])
            if args["release_id"]:
                _get(db, _release_query(principal), Release.id, args["release_id"])
            if args["deployment_id"]:
                _get(db, _deployment_query(principal), Deployment.id, args["deployment_id"])
            filters = body.model_dump(exclude={"cursor"})
            filters["device_id"] = str(filters["device_id"])
            filters["release_id"] = str(filters["release_id"]) if filters["release_id"] else None
            filters["deployment_id"] = (
                str(filters["deployment_id"]) if filters["deployment_id"] else None
            )
            data = history.get_history(
                db,
                **filters,
                cursor=cursor,
                visible_deployments=_deployment_query(principal).with_only_columns(Deployment.id),
            )
            items = [_project(s.HistoryItem, item) for item in data["items"]]
            positions = [
                history._encode_cursor(item["server_time"], item["kind"], item["source_id"])
                for item in data["items"]
            ]
            result = _page(items, positions, data["next_cursor"] is not None, binding)
        else:
            limit = args["limit"]
            model: Any
            if name == "ota_devices_list":
                model, query = Device, _device_query(principal)
                if args["product"] is not None:
                    query = query.where(Device.product == args["product"])
                if args["state"] == "never_seen":
                    query = query.where(Device.last_seen_at.is_(None))
                elif args["state"] == "online":
                    query = query.where(Device.last_seen_at >= now - timedelta(minutes=60))
                elif args["state"] == "offline":
                    query = query.where(Device.last_seen_at < now - timedelta(minutes=60))
            elif name == "ota_releases_list":
                model, query = Release, _release_query(principal)
                for field in ("product", "hardware_revision", "state"):
                    if args[field] is not None:
                        query = query.where(getattr(Release, field) == args[field])
            else:
                model, query = Deployment, _deployment_query(principal)
                for field in ("device_id", "release_id", "state"):
                    if args[field] is not None:
                        query = query.where(
                            getattr(Deployment, "control_state" if field == "state" else field)
                            == args[field]
                        )
            if cursor:
                stamp, identifier = decode_cursor(cursor)
                query = query.where(
                    or_(
                        model.created_at < stamp,
                        and_(model.created_at == stamp, model.id < identifier),
                    )
                )
            rows = list(
                db.scalars(
                    query.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)
                )
            )
            more, rows = len(rows) > limit, rows[:limit]
            items = []
            for row in rows:
                if isinstance(row, Device):
                    items.append(_device(db, row, now, principal, False))
                elif isinstance(row, Release):
                    items.append(
                        _project(s.ReleaseSummary, catalog.release_response(row, directory))
                    )
                else:
                    items.append(
                        _project(
                            s.DeploymentSummary, deployments.deployment_response(row).model_dump()
                        )
                    )
            result = _page(
                items, [encode_cursor(row.created_at, row.id) for row in rows], more, binding
            )
    result = output_model.model_validate(result).model_dump(mode="json")
    while len(_json(result)) > _MAX_PAGE_BYTES and result.get("notes"):
        result["notes"] = result["notes"][: len(result["notes"]) // 2]
        result["notes_truncated"] = True
    if len(_json(result)) > _MAX_PAGE_BYTES:
        raise APIError(503, "response_too_large")
    return result
