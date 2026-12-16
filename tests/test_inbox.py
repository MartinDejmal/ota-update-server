import hashlib
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_firmware_upload import image_bytes, upload, uploaded  # noqa: F401

from app.config import Settings
from app.errors import APIError
from app.firmware import inbox
from app.firmware.staging import staging_lock
from app.firmware.upload import upload_slot
from app.storage import Storage


@pytest.fixture
def source(tmp_path, monkeypatch):
    settings = Settings(
        public_base_url="https://ota.test",
        data_dir=tmp_path / "data",
        mcp_inbox_dir=tmp_path / "inbox",
    )
    settings.mcp_inbox_dir.mkdir()
    storage = Storage(settings.data_dir)
    storage.initialize()
    monkeypatch.setattr(
        inbox, "_trusted_readonly", lambda path, descriptor=None: path == settings.mcp_inbox_dir
    )
    data = image_bytes()
    artifact_id = str(uuid4())
    path = settings.mcp_inbox_dir / f"{artifact_id}.bin"
    path.write_bytes(data)
    payload = {
        "artifact_id": artifact_id,
        "expected_sha256": hashlib.sha256(data).hexdigest(),
        "expected_size": len(data),
        "metadata": {
            "product": "meteo",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "test",
            "build": 1,
            "version": "1.0",
        },
    }
    return SimpleNamespace(settings=settings, storage=storage), payload, path


def failure(source, code):
    state, payload, _ = source
    with pytest.raises(APIError) as caught, inbox.prepare_import(state, payload):
        pytest.fail("Import unexpectedly succeeded")
    assert caught.value.code == code
    assert not list(state.storage.tmp_dir.iterdir())
    assert not list(state.storage.firmware_dir.iterdir())
    with upload_slot(state):
        pass


def test_available_fails_closed(source, monkeypatch):
    state, _, _ = source
    assert inbox.available(state.settings)
    monkeypatch.setattr(inbox, "_trusted_readonly", lambda _: False)
    assert not inbox.available(state.settings)
    failure(source, "inbox_unavailable")
    state.settings.mcp_inbox_dir = None
    assert not inbox.available(state.settings)


def test_outside_data_required(source):
    state, _, _ = source
    state.settings.mcp_inbox_dir = state.storage.tmp_dir
    assert not inbox.available(state.settings)


def test_relative_directory_rejected(source):
    state, _, _ = source
    state.settings.mcp_inbox_dir = state.settings.mcp_inbox_dir.relative_to(
        state.settings.mcp_inbox_dir.anchor
    )
    assert not inbox.available(state.settings)


def test_hardlinked_artifact_rejected(source):
    path = source[2]
    os.link(path, path.with_suffix(".alias"))
    failure(source, "inbox_io_error")


def test_internal_snapshot_accepted(source):
    state, payload, _ = source
    payload["_snapshot"] = "internal approval precondition"
    with inbox.prepare_import(state, payload) as prepared:
        assert prepared.sha256 == payload["expected_sha256"]


def test_independent_copy_slot_and_staging_held_through_commit(source):
    state, payload, path = source
    with inbox.prepare_import(state, payload) as prepared:
        staged = next(state.storage.tmp_dir.glob("*.upload"))
        with pytest.raises(OSError), staging_lock(staged, blocking=False):
            pass
        with pytest.raises(APIError) as caught, upload_slot(state):
            pass
        assert caught.value.code == "upload_busy"
        path.write_bytes(b"changed by producer")
        path.unlink()
        destination = state.storage.firmware_dir / prepared.storage_key
        assert destination.read_bytes() == image_bytes()
        assert prepared.metadata.model_dump() == {**payload["metadata"], "notes": ""}
    assert not list(state.storage.tmp_dir.iterdir())
    with upload_slot(state):
        pass


@pytest.mark.parametrize(
    "field,value",
    [
        ("artifact_id", "../escape"),
        ("artifact_id", "12345678-1234-1234-9234-123456789012"),
        ("expected_sha256", "a"),
        ("expected_size", True),
        ("expected_size", 0),
        ("path", "/etc/passwd"),
    ],
)
def test_payload_validation(source, field, value):
    source[1][field] = value
    failure(source, "invalid_import")


def test_missing_artifact(source):
    source[2].unlink()
    failure(source, "inbox_io_error")


def test_swapped_artifact(source, monkeypatch):
    original = inbox.available

    def swap(settings):
        result = original(settings)
        source[2].write_bytes(b"swapped")
        return result

    monkeypatch.setattr(inbox, "available", swap)
    failure(source, "artifact_mismatch")


@pytest.mark.parametrize("field,value", [("expected_sha256", "0" * 64), ("expected_size", 1)])
def test_approved_hash_and_size_required(source, field, value):
    source[1][field] = value
    failure(source, "artifact_mismatch")


def test_actual_limit_plus_one(source):
    state, _payload, path = source
    state.settings.max_firmware_bytes = len(image_bytes())
    path.write_bytes(image_bytes() + b"x")
    failure(source, "firmware_too_large")


def test_growing_input_bounded_during_copy(source, monkeypatch):
    state, _, _ = source
    state.settings.max_firmware_bytes = len(image_bytes())
    original = os.read
    delivered = False

    def growing(fd, amount):
        nonlocal delivered
        data = original(fd, amount)
        if not data and not delivered:
            delivered = True
            return b"x"
        return data

    monkeypatch.setattr(inbox.os, "read", growing)
    failure(source, "firmware_too_large")


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_symlinks_rejected(source, kind):
    state, _, path = source
    target = path.with_suffix(".target")
    path.rename(target)
    try:
        if kind == "file":
            path.symlink_to(target)
        else:
            directory = state.settings.mcp_inbox_dir
            moved = directory.with_name("other")
            directory.rename(moved)
            directory.symlink_to(moved, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("Symlink creation requires Windows developer mode")
    failure(source, "inbox_io_error" if kind == "file" else "inbox_unavailable")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_fifo_rejected_without_blocking(source):
    source[2].unlink()
    os.mkfifo(source[2])
    failure(source, "inbox_io_error")


def test_directory_artifact_rejected(source):
    source[2].unlink()
    source[2].mkdir()
    failure(source, "inbox_io_error")


def test_invalid_image_uses_shared_validation(source):
    data = b"not firmware"
    source[2].write_bytes(data)
    source[1].update(expected_sha256=hashlib.sha256(data).hexdigest(), expected_size=len(data))
    failure(source, "invalid_firmware")


def test_disk_full_cleans_and_releases_capacity(source, monkeypatch):
    def disk_full(_):
        raise OSError("disk full")

    monkeypatch.setattr(inbox.os, "fsync", disk_full)
    failure(source, "inbox_io_error")


def test_http_and_mcp_share_capacity_and_validation(uploaded, tmp_path, monkeypatch):  # noqa: F811
    client, _, settings = uploaded
    directory = tmp_path.parent / f"inbox-{uuid4()}"
    directory.mkdir()
    settings.mcp_inbox_dir = directory
    monkeypatch.setattr(inbox, "_trusted_readonly", lambda p, descriptor=None: p == directory)
    data = image_bytes()
    artifact_id = str(uuid4())
    (directory / f"{artifact_id}.bin").write_bytes(data)
    payload = {
        "artifact_id": artifact_id,
        "expected_sha256": hashlib.sha256(data).hexdigest(),
        "expected_size": len(data),
        "metadata": {
            "product": "meteo",
            "hardware_revision": "v1",
            "chip": "esp32",
            "ota_layout": "ab",
            "signing_profile": "test",
            "build": 1,
            "version": "1.0",
        },
    }
    state = client.app.state
    with inbox.prepare_import(state, payload):
        assert upload(client, data).status_code == 429
    with (
        upload_slot(state),
        pytest.raises(APIError) as caught,
        inbox.prepare_import(state, payload),
    ):
        pass
    assert caught.value.code == "upload_busy"
    assert upload(client, data).status_code == 201
    payload["metadata"]["chip"] = "esp32s3"
    with pytest.raises(APIError) as caught, inbox.prepare_import(state, payload):
        pass
    assert caught.value.code == "invalid_firmware"
