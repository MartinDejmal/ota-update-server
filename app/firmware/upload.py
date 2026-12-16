"""Bounded multipart upload directly to persistent staging storage."""

import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Lock
from typing import BinaryIO

from fastapi import APIRouter, Request
from pydantic import UUID4, BaseModel, ValidationError
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.concurrency import run_in_threadpool

from app.db.models import AdminSession
from app.errors import APIError
from app.firmware.staging import staging_lock
from app.schemas import ReleaseMetadata
from app.security.admin import COOKIE, admin_actor
from app.security.admin import digest as token_digest
from app.services import write_transaction
from app.services.upload import prepare_release, register_release

_slots_lock = Lock()


@contextmanager
def upload_slot(state):
    """Share the same bounded capacity between HTTP uploads and inbox imports."""
    with _slots_lock:
        if not hasattr(state, "upload_slots"):
            state.upload_slots = BoundedSemaphore(state.settings.max_concurrent_uploads)
        slots = state.upload_slots
    if not slots.acquire(blocking=False):
        raise APIError(429, "upload_busy", headers={"Retry-After": "1"})
    try:
        yield
    finally:
        slots.release()


class UploadedRelease(BaseModel):
    id: UUID4
    sha256: str
    size: int


class StagedMultipart:
    def __init__(self, path: Path, file: BinaryIO, maximum: int):
        self.path = path
        self.file = file
        self.maximum = maximum
        self.size = 0
        self.hasher = hashlib.sha256()
        self.metadata = bytearray()
        self.headers = bytearray()
        self.field = bytearray()
        self.value = bytearray()
        self.part = ""
        self.seen: set[str] = set()
        self.ended = False

    def callbacks(self):
        return {
            name: getattr(self, name)
            for name in (
                "on_part_begin",
                "on_header_field",
                "on_header_value",
                "on_header_end",
                "on_headers_finished",
                "on_part_data",
                "on_end",
            )
        }

    def on_part_begin(self):
        self.headers.clear()
        self.field.clear()
        self.value.clear()
        self.part = ""

    def on_header_field(self, data, start, end):
        self.field.extend(data[start:end])
        if len(self.field) + len(self.headers) > 8192:
            raise APIError(413, "request_too_large")

    def on_header_value(self, data, start, end):
        self.value.extend(data[start:end])
        if len(self.value) + len(self.field) + len(self.headers) > 8192:
            raise APIError(413, "request_too_large")

    def on_header_end(self):
        self.headers.extend(self.field + b":" + self.value + b"\n")
        self.field.clear()
        self.value.clear()

    def on_headers_finished(self):
        for line in self.headers.splitlines():
            name, _, value = line.partition(b":")
            if name.lower() == b"content-disposition":
                disposition, options = parse_options_header(bytes(value.strip()))
                if disposition != b"form-data":
                    raise APIError(422, "invalid_multipart")
                self.part = options.get(b"name", b"").decode("ascii", errors="replace")
        if self.part not in {"file", "metadata"} or self.part in self.seen:
            raise APIError(422, "invalid_multipart")
        self.seen.add(self.part)

    def on_part_data(self, data, start, end):
        chunk = data[start:end]
        if self.part == "file":
            self.size += len(chunk)
            if self.size > self.maximum:
                raise APIError(413, "firmware_too_large")
            self.file.write(chunk)
            self.hasher.update(chunk)
        else:
            if len(self.metadata) + len(chunk) > 16384:
                raise APIError(413, "metadata_too_large")
            self.metadata.extend(chunk)

    def on_end(self):
        self.ended = True


def finalize_upload(request: Request, staged: StagedMultipart) -> dict:
    if not staged.ended or staged.seen != {"metadata", "file"} or not staged.size:
        raise APIError(422, "invalid_multipart")
    try:
        metadata = ReleaseMetadata.model_validate_json(bytes(staged.metadata))
    except ValidationError:
        raise APIError(422, "invalid_metadata") from None
    staged.file.flush()
    os.fsync(staged.file.fileno())
    staged.file.close()
    prepared = prepare_release(
        staged.path,
        request.app.state.storage.firmware_dir,
        metadata,
        sha256=staged.hasher.hexdigest(),
        size=staged.size,
    )
    with write_transaction(request.app.state.database) as session:
        # Upload I/O can outlive an administrator session; recheck under the write lock.
        now = request.app.state.clock()
        login = session.get(AdminSession, token_digest(request.cookies.get(COOKIE, "")))
        if not login or login.expires_at <= now:
            raise APIError(401, "authentication_required")
        return register_release(session, prepared, actor=admin_actor(session), now=now)


def add_upload_routes(router: APIRouter) -> None:
    @router.post(
        "/releases",
        status_code=201,
        response_model=UploadedRelease,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file", "metadata"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "metadata": {"type": "string"},
                            },
                        }
                    }
                },
            }
        },
    )
    async def upload(request: Request):
        with upload_slot(request.app.state):
            return await receive_upload(request)


async def receive_upload(request: Request):
    media, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary", b"")
    if (
        media != b"multipart/form-data"
        or not boundary
        or len(boundary) > 70
        or any(c < 32 or c > 126 for c in boundary)
    ):
        raise APIError(415, "invalid_multipart_type")
    maximum = request.app.state.settings.max_firmware_bytes
    descriptor, filename = tempfile.mkstemp(
        dir=request.app.state.storage.tmp_dir, prefix="ota-upload-", suffix=".upload"
    )
    path = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as file, staging_lock(path):
            staged = StagedMultipart(path, file, maximum)
            parser = MultipartParser(boundary, staged.callbacks())
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > maximum + 65536:
                    raise APIError(413, "request_too_large")
                await run_in_threadpool(parser.write, chunk)
            await run_in_threadpool(parser.finalize)
            return await run_in_threadpool(finalize_upload, request, staged)
    except MultipartParseError:
        raise APIError(422, "invalid_multipart") from None
    finally:
        path.unlink(missing_ok=True)
        path.with_suffix(".lock").unlink(missing_ok=True)
