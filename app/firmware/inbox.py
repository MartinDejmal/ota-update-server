"""Import approved artifacts from a dedicated, read-only local inbox."""

import hashlib
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.config import Settings
from app.errors import APIError
from app.firmware.staging import staging_lock
from app.firmware.upload import upload_slot
from app.services.release_changes import ImportPayload
from app.services.upload import PreparedRelease, prepare_release


def _trusted_readonly(directory: Path, descriptor: int | None = None) -> bool:
    """Deployment trust check; tests may replace this with a trusted fixture check."""
    if sys.platform != "linux":
        return False
    info = os.statvfs(directory) if descriptor is None else os.fstatvfs(descriptor)
    if not info.f_flag & os.ST_RDONLY:
        return False
    # A read-only root filesystem is insufficient: require an exact dedicated mount.
    with Path("/proc/self/mountinfo").open(encoding="utf-8") as mounts:
        for line in mounts:
            fields = line.split(" - ", 1)[0].split()
            if len(fields) < 6:
                continue
            mountpoint = re.sub(
                r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4]
            )
            if Path(mountpoint) == directory:
                return "ro" in fields[5].split(",")
    return False


def _directory(settings: Settings) -> Path:
    if settings.mcp_inbox_dir is None:
        raise OSError("Inbox is not configured")
    if not settings.mcp_inbox_dir.is_absolute():
        raise OSError("Inbox must be an absolute path")
    directory = settings.mcp_inbox_dir.absolute()
    data = settings.data_dir.resolve()
    if directory == data or directory.is_relative_to(data) or data.is_relative_to(directory):
        raise OSError("Inbox must be separate from data")
    # Reject every linked component, including Windows junctions/reparse points.
    for component in (*reversed(directory.parents), directory):
        info = component.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise OSError("Untrusted inbox directory")
    if (
        directory.resolve() != directory
        or not os.access(directory, os.R_OK | os.X_OK)
        or not _trusted_readonly(directory)
    ):
        raise OSError("Inbox is not a trusted read-only directory")
    return directory


def available(settings: Settings) -> bool:
    """Fail closed when the dedicated read-only inbox is absent or untrusted."""
    try:
        _directory(settings)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


@contextmanager
def _source(settings: Settings, filename: str) -> Iterator[int]:
    directory = _directory(settings)
    descriptor = None
    source = None
    try:
        if os.name == "posix":
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # type: ignore[attr-defined]
            descriptor = os.open(directory.anchor, flags)
            for component in directory.parts[1:]:
                child = os.open(component, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            if not os.path.samestat(os.fstat(descriptor), directory.stat()):
                raise OSError("Inbox changed")
            if not _trusted_readonly(directory, descriptor):
                raise OSError("Opened inbox is not read-only")
            source = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,  # type: ignore[attr-defined]
                dir_fd=descriptor,
            )
        else:
            # The production trust check disables imports on non-Linux platforms.
            path = directory / filename
            before = path.lstat()
            if stat.S_ISLNK(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400:
                raise OSError("Linked artifact")
            source = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            if not os.path.samestat(os.fstat(source), before):
                raise OSError("Artifact changed")
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Artifact must be a singly linked regular file")
        yield source
    finally:
        if source is not None:
            os.close(source)
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def prepare_import(state: Any, payload: dict) -> Iterator[PreparedRelease]:
    """Hold staging ownership and upload capacity through the caller's commit."""
    try:
        approved = ImportPayload.model_validate(
            {key: value for key, value in payload.items() if key != "_snapshot"}
        )
    except ValidationError:
        raise APIError(422, "invalid_import") from None
    maximum = state.settings.max_firmware_bytes
    if approved.expected_size > maximum:
        raise APIError(413, "firmware_too_large")
    if not available(state.settings):
        raise APIError(503, "inbox_unavailable")
    path = None
    with upload_slot(state):
        try:
            with ExitStack() as source_stack:
                source = source_stack.enter_context(
                    _source(state.settings, f"{approved.artifact_id}.bin")
                )
                if os.fstat(source).st_size > maximum:
                    raise APIError(413, "firmware_too_large")
                descriptor, name = tempfile.mkstemp(
                    dir=state.storage.tmp_dir, prefix="ota-upload-", suffix=".upload"
                )
                path = Path(name)
                with os.fdopen(descriptor, "wb") as target, staging_lock(path):
                    size = 0
                    hasher = hashlib.sha256()
                    while chunk := os.read(source, min(65536, maximum - size + 1)):
                        size += len(chunk)
                        if size > maximum:
                            raise APIError(413, "firmware_too_large")
                        target.write(chunk)
                        hasher.update(chunk)
                    if (
                        size != approved.expected_size
                        or hasher.hexdigest() != approved.expected_sha256
                    ):
                        raise APIError(422, "artifact_mismatch")
                    target.flush()
                    os.fsync(target.fileno())
                    target.close()
                    source_stack.close()
                    prepared = prepare_release(
                        path,
                        state.storage.firmware_dir,
                        approved.metadata,
                        sha256=hasher.hexdigest(),
                        size=size,
                    )
                    yield prepared
        except OSError:
            raise APIError(503, "inbox_io_error") from None
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
                path.with_suffix(".lock").unlink(missing_ok=True)
