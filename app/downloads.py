"""Attempt-scoped firmware transfers with durable request and completion evidence."""

import logging
import os
import stat
from threading import BoundedSemaphore, Lock
from typing import Annotated, BinaryIO
from uuid import uuid4

import anyio
from fastapi import APIRouter, Query, Request, Security
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import UUID4
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.db.models import Attempt, Deployment, DownloadRequest, Release
from app.errors import APIError
from app.firmware.catalog import release_availability
from app.policy import expire_attempts
from app.security.device import authenticate_device, device_bearer

logger = logging.getLogger(__name__)
CHUNK_SIZE = 64 * 1024


class FirmwareReadError(RuntimeError):
    """Keep file failures distinct from Starlette's OSError disconnect handling."""


def finish_download(request: Request, download_id: str, status: int, count: int) -> None:
    """A failed final write leaves the already committed request visibly incomplete."""
    try:
        with request.app.state.database.session() as db, db.begin():
            download = db.get(DownloadRequest, download_id)
            if download is not None:
                download.finished_at = request.app.state.clock()
                download.http_status = status
                download.bytes_sent = count
    except (SQLAlchemyError, OSError):
        logger.exception("Could not finalize firmware transfer %s", download_id)


class FirmwareResponse(StreamingResponse):
    def __init__(
        self,
        request: Request,
        download_id: str,
        file: BinaryIO,
        size: int,
        sha256: str,
        semaphore: BoundedSemaphore,
    ):
        self.request = request
        self.download_id = download_id
        self.file = file
        self.semaphore = semaphore

        def chunks():
            remaining = size
            while remaining:
                try:
                    chunk = file.read(min(CHUNK_SIZE, remaining))
                except OSError as exc:
                    raise FirmwareReadError("Could not read firmware") from exc
                if not chunk:
                    raise FirmwareReadError("Firmware became truncated during transfer")
                remaining -= len(chunk)
                yield chunk

        super().__init__(
            chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(size),
                "ETag": f'"{sha256}"',
                "Cache-Control": "private, no-store",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        count = 0
        completed = False
        status = 499

        async def tracked_send(message):
            nonlocal count, completed
            await send(message)
            if message["type"] == "http.response.body":
                count += len(message.get("body", b""))
                completed = not message.get("more_body", False)

        try:
            await super().__call__(scope, receive, tracked_send)
            if completed:
                status = 200
        except (ClientDisconnect, anyio.get_cancelled_exc_class()):
            raise
        except BaseException:
            status = 500
            raise
        finally:
            try:
                self.file.close()
                # Cancellation must not discard the transfer's diagnostic outcome.
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(
                        finish_download, self.request, self.download_id, status, count
                    )
            finally:
                self.semaphore.release()


def add_download_routes(router: APIRouter) -> None:
    semaphore: BoundedSemaphore | None = None
    semaphore_lock = Lock()

    @router.get(
        "/releases/{release_id}/firmware",
        response_class=StreamingResponse,
        responses={
            200: {
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                }
            }
        },
    )
    def download_firmware(
        request: Request,
        release_id: UUID4,
        attempt_id: Annotated[UUID4, Query()],
        auth: Annotated[HTTPAuthorizationCredentials | None, Security(device_bearer)],
    ):
        nonlocal semaphore
        with semaphore_lock:
            if semaphore is None:
                semaphore = BoundedSemaphore(request.app.state.settings.max_concurrent_downloads)
            limiter = semaphore
        if not limiter.acquire(blocking=False):
            raise APIError(429, "rate_limited", headers={"Retry-After": "1"})
        file = None
        handed_off = False
        try:
            authorization = f"{auth.scheme} {auth.credentials}" if auth else None
            denied = False
            download_id = str(uuid4())
            with request.app.state.database.session() as db, db.begin():
                db.execute(text("BEGIN IMMEDIATE"))
                device = authenticate_device(authorization, db)
                request.state.device_id = device.id
                request.state.attempt_id = str(attempt_id)
                request.state.release_id = str(release_id)
                now = request.app.state.clock()
                expire_attempts(db, device.id, request.app.state.settings, now)
                attempt = db.get(Attempt, str(attempt_id))
                deployment = db.get(Deployment, attempt.deployment_id) if attempt else None
                release = db.get(Release, str(release_id))
                denied = (
                    attempt is None
                    or attempt.device_id != device.id
                    or attempt.status not in {"started", "image_verified"}
                    or deployment is None
                    or deployment.device_id != device.id
                    or deployment.control_state != "active"
                    or deployment.release_id != str(release_id)
                    or release is None
                    or attempt.to_firmware.get("build") != release.build
                    or attempt.to_firmware.get("sha256") != release.artifact_sha256
                    or release_availability(request.app.state.storage.firmware_dir, release)
                    != "available"
                )
                if not denied:
                    assert attempt is not None and release is not None
                    try:
                        file = (request.app.state.storage.firmware_dir / release.storage_key).open(
                            "rb"
                        )
                        info = os.fstat(file.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_size != release.size:
                            denied = True
                    except OSError:
                        denied = True
                    if not denied:
                        attempt.last_activity_at = now
                        db.add(
                            DownloadRequest(
                                id=download_id,
                                attempt_id=attempt.id,
                                requested_at=now,
                                bytes_sent=0,
                            )
                        )
                        size, sha256 = release.size, release.artifact_sha256
            # Commit timeout projections even when the object cannot be downloaded.
            if denied:
                raise APIError(404, "not_found")
            assert file is not None
            response = FirmwareResponse(request, download_id, file, size, sha256, limiter)
            handed_off = True
            return response
        except SQLAlchemyError as exc:
            raise APIError(503, "unavailable") from exc
        finally:
            if not handed_off:
                if file is not None:
                    file.close()
                limiter.release()
