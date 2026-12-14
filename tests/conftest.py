from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.db.models import Device, Release
from app.main import create_app
from app.security.device import device_token_digest, new_device_token


@pytest.fixture
def station(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    token = new_device_token()
    compatibility = {
        "product": "meteo",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "prod",
    }
    device_id, release_id = str(uuid4()), str(uuid4())
    with database.session() as db, db.begin():
        db.add(
            Device(
                id=device_id,
                name="station",
                token_digest=device_token_digest(token),
                **compatibility,
            )
        )
        db.add(
            Release(
                id=release_id,
                build=2,
                version="2",
                artifact_sha256="b" * 64,
                size=4,
                storage_key="b" * 64 + ".bin",
                **compatibility,
            )
        )
    clock = [datetime(2026, 12, 14, tzinfo=UTC)]
    app = create_app(settings, clock=lambda: clock[0])
    with TestClient(
        app, base_url="https://ota.test", headers={"Authorization": f"Bearer {token}"}
    ) as client:
        (settings.firmware_dir / ("b" * 64 + ".bin")).write_bytes(b"test")
        yield client, database, clock, device_id, release_id
    database.dispose()
