from pathlib import Path

import pytest

from app.config import Settings
from app.db import Database
from app.db.models import Device
from app.errors import APIError
from app.security.device import authenticate_device, device_token_digest, new_device_token


def test_device_token_lookup_tracks_rotation_and_revocation(tmp_path: Path) -> None:
    database = Database(Settings(data_dir=tmp_path, public_base_url="https://ota.test"))
    database.upgrade()
    token = new_device_token()
    next_token = new_device_token()
    try:
        with database.session() as session, session.begin():
            device = Device(
                name="Station",
                product="station",
                hardware_revision="v1",
                chip="esp32",
                ota_layout="ab",
                signing_profile="test",
                token_digest=device_token_digest(token),
            )
            session.add(device)
        with database.session() as session, session.begin():
            authenticated = authenticate_device(f"bearer {token}", session)
            assert authenticated.id == device.id
            assert authenticated.token_digest != token
            authenticated.token_digest = device_token_digest(next_token)
        with database.session() as session, session.begin():
            with pytest.raises(APIError) as old:
                authenticate_device(f"Bearer {token}", session)
            assert old.value.status_code == 401
            authenticate_device(f"Bearer {next_token}", session).token_digest = None
        with database.session() as session, pytest.raises(APIError) as revoked:
            authenticate_device(f"Bearer {next_token}", session)
        assert revoked.value.status_code == 401
    finally:
        database.dispose()
