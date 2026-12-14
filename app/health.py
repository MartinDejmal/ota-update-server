"""Health probes deliberately do not create device history."""

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.db import SchemaError

router = APIRouter()


@router.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
def ready(request: Request) -> dict[str, str]:
    try:
        request.app.state.database.verify_schema()
        request.app.state.storage.verify_ready()
    except (OSError, SchemaError, SQLAlchemyError):
        raise HTTPException(503, "not_ready") from None
    return {"status": "ready"}
