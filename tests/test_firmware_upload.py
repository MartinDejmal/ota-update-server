import hashlib
import json
import re
import struct
import zlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.requests import ClientDisconnect

from app.config import Settings
from app.db import Database
from app.db.models import Release
from app.main import create_app
from app.security.admin_commands import create_admin


def image_bytes(version="1.0", signed=False):
    header = bytearray(24)
    header[0:2] = bytes([0xE9, 1])
    header[23] = 1
    data = bytearray(256)
    struct.pack_into("<I", data, 0, 0xABCD5432)
    data[16 : 16 + len(version)] = version.encode()
    result = bytes(header) + struct.pack("<II", 0x3F400020, len(data)) + bytes(data)
    checksum = 0xEF
    for byte in data:
        checksum ^= byte
    result += b"\0" * ((15 - len(result) % 16) % 16) + bytes([checksum])
    result += hashlib.sha256(result).digest()
    if signed:
        block = bytearray(1216)
        block[:2] = bytes([0xE7, 2])
        struct.pack_into("<I", block, 1196, zlib.crc32(block[:1196]))
        result += b"\xff" * (-len(result) % 4096) + block + b"\xff" * (4096 - 1216)
    return result


@pytest.fixture
def uploaded(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    create_admin(database, "admin", "test-password")
    app = create_app(settings)
    with TestClient(app, base_url="https://ota.test") as client:
        page = client.get("/admin/login")
        token = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        client.post(
            "/admin/login",
            data={"username": "admin", "password": "test-password", "csrf_token": token},
        )
        yield client, database, settings
    database.dispose()


def upload(client, payload, build=1):
    metadata = {
        "product": "meteo",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
        "build": build,
        "version": "1.0",
    }
    return client.post(
        "/api/v1/admin/releases",
        headers={"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")},
        files={"file": ("../../escape.bin", payload), "metadata": (None, json.dumps(metadata))},
    )


def test_upload_and_duplicate(uploaded):
    client, database, settings = uploaded
    payload = image_bytes()
    result = upload(client, payload)
    assert result.status_code == 201, result.text
    sha = hashlib.sha256(payload).hexdigest()
    assert result.json()["sha256"] == sha
    assert (settings.firmware_dir / f"{sha}.bin").read_bytes() == payload
    assert upload(client, payload).status_code == 409
    assert upload(client, payload, 2).status_code == 201
    assert list(settings.tmp_dir.iterdir()) == []
    with database.session() as db:
        assert len(list(db.scalars(select(Release)))) == 2


@pytest.mark.parametrize(
    "payload", [b"", b"junk", image_bytes()[:-3], image_bytes()[:-32] + b"x" * 32]
)
def test_reject_invalid(uploaded, payload):
    client, database, settings = uploaded
    assert upload(client, payload).status_code == 422
    with database.session() as db:
        assert db.scalar(select(Release)) is None
    assert not list(settings.tmp_dir.iterdir())


def test_signed_bytes_preserved(uploaded):
    client, _database, settings = uploaded
    payload = image_bytes(signed=True)
    result = upload(client, payload)
    assert result.status_code == 201, result.text
    assert (settings.firmware_dir / (result.json()["sha256"] + ".bin")).read_bytes() == payload


def test_disk_failure_never_commits(uploaded):
    client, database, settings = uploaded
    with patch("app.firmware.upload.os.fsync", side_effect=OSError("disk full")):
        assert upload(client, image_bytes()).status_code == 503
    with database.session() as db:
        assert db.scalar(select(Release)) is None
    assert not list(settings.tmp_dir.iterdir())


def test_missing_closing_boundary_is_rejected(uploaded):
    client, _database, settings = uploaded
    result = client.post(
        "/api/v1/admin/releases",
        headers={
            "X-CSRF-Token": client.cookies.get("__Host-ota_csrf"),
            "Content-Type": "multipart/form-data; boundary=broken",
        },
        content=b'--broken\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n{}',
    )
    assert result.status_code == 422
    assert not list(settings.tmp_dir.iterdir())


def test_disconnect_after_file_bytes_cleans_staging_and_releases_slot(uploaded):
    client, database, settings = uploaded

    async def disconnect(_request):
        yield b'--probe\r\nContent-Disposition: form-data; name="file"; filename="app.bin"\r\n\r\n'
        yield image_bytes()
        assert len(list(settings.tmp_dir.iterdir())) == 1
        raise ClientDisconnect

    with patch("starlette.requests.Request.stream", disconnect):
        client.post(
            "/api/v1/admin/releases",
            headers={
                "X-CSRF-Token": client.cookies.get("__Host-ota_csrf"),
                "Content-Type": "multipart/form-data; boundary=probe",
            },
            content=b"",
        )
    with database.session() as db:
        assert db.scalar(select(Release)) is None
    assert not list(settings.tmp_dir.iterdir())
    assert not list(settings.firmware_dir.iterdir())
    assert upload(client, image_bytes()).status_code == 201


def test_upload_requires_authorization_before_reading_body(uploaded):
    client, _database, settings = uploaded

    async def unread_body(_request):
        pytest.fail("The upload body was read before authorization.")
        yield b""

    with patch("starlette.requests.Request.stream", unread_body):
        assert client.post("/api/v1/admin/releases", content=b"opaque").status_code == 403
        client.cookies.clear()
        assert client.post("/api/v1/admin/releases", content=b"opaque").status_code == 401
    assert not list(settings.tmp_dir.iterdir())


def test_limit_and_post_publication_failure(uploaded):
    client, database, settings = uploaded
    settings.max_firmware_bytes = 100
    assert upload(client, image_bytes()).status_code == 413
    settings.max_firmware_bytes = 8388608
    with patch("app.firmware.upload.record_admin_change", side_effect=OSError("DB failed")):
        assert upload(client, image_bytes()).status_code == 503
    with database.session() as db:
        assert db.scalar(select(Release)) is None
    assert len(list(settings.firmware_dir.iterdir())) == 1
    assert not list(settings.tmp_dir.iterdir())
