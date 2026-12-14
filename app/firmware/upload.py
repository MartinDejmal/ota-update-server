"""Bounded multipart upload directly to persistent staging storage."""

import hashlib
import os
import tempfile
from pathlib import Path
from threading import BoundedSemaphore
from typing import BinaryIO
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import UUID4, BaseModel, ValidationError
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from sqlalchemy import select, text
from starlette.concurrency import run_in_threadpool

from app.db.models import AdminCredential, AdminSession, Release
from app.errors import APIError
from app.firmware.artifacts import publish_artifact, validate_artifact
from app.firmware.staging import staging_lock
from app.schemas import ReleaseMetadata
from app.security.admin import COOKIE
from app.security.admin import digest as token_digest
from app.security.audit import record_admin_change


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
    image_metadata = validate_artifact(staged.path, metadata)
    digest = staged.hasher.hexdigest()
    destination = request.app.state.storage.firmware_dir / f"{digest}.bin"
    publish_artifact(staged.path, destination, digest)
    with request.app.state.database.session() as session, session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        login = session.get(AdminSession, token_digest(request.cookies.get(COOKIE, "")))
        if not login or login.expires_at <= request.app.state.clock():
            raise APIError(401, "authentication_required")
        if session.scalar(
            select(Release).where(
                Release.product == metadata.product, Release.build == metadata.build
            )
        ):
            raise APIError(409, "release_exists")
        credential = session.get(AdminCredential, 1)
        release = Release(
            id=str(uuid4()),
            artifact_sha256=digest,
            size=staged.size,
            storage_key=destination.name,
            image_metadata=image_metadata,
            created_at=request.app.state.clock(),
            **metadata.model_dump(),
        )
        session.add(release)
        audit = record_admin_change(
            session,
            actor=credential.username,
            action="release.create",
            object_type="release",
            object_id=release.id,
            change={
                "build": release.build,
                "product": release.product,
                "sha256": digest,
                "size": staged.size,
            },
        )
        audit.received_at = request.app.state.clock()
        session.flush()
        return {"id": release.id, "sha256": digest, "size": staged.size}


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
        if not hasattr(request.app.state, "upload_slots"):
            request.app.state.upload_slots = BoundedSemaphore(
                request.app.state.settings.max_concurrent_uploads
            )
        slots = request.app.state.upload_slots
        if not slots.acquire(blocking=False):
            raise APIError(429, "upload_busy", headers={"Retry-After": "1"})
        try:
            return await receive_upload(request)
        finally:
            slots.release()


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
