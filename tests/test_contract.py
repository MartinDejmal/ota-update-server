from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings, firmware_url
from app.errors import APIError, install_api_contract
from app.schemas import CheckInIn, EventBatch, StartAttempt


def body():
    return {
        "request_id": str(uuid4()),
        "firmware": {"build": 42, "sha256": "a" * 64},
        "ota_slot_size": 1024,
        "events": [],
    }


@pytest.fixture
def client():
    app = FastAPI()
    app.state.settings = Settings(public_base_url="https://ota.example.org")
    install_api_contract(app)

    @app.post("/api/v1/check-in")
    def check_in(value: CheckInIn):
        return value.model_dump(mode="json")

    @app.get("/failure/{status}")
    def failure(status: int):
        if status == 503:
            raise OSError("secret path and token")
        raise APIError(status, "invalid_transition")

    return TestClient(app)


def test_valid_body(client):
    response = client.post("/api/v1/check-in", json=body())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_id", "bad"),
        ("battery_mv", -1),
        ("rssi", 1),
        ("ota_slot_size", True),
        ("extra", "secret"),
    ],
)
def test_invalid_fields(client, field, value):
    payload = body()
    payload[field] = value
    response = client.post("/api/v1/check-in", json=payload)
    assert response.status_code == 422
    assert "secret" not in response.text


def test_content_and_size(client):
    assert (
        client.post(
            "/api/v1/check-in", content=b"{}", headers={"content-type": "text/plain"}
        ).status_code
        == 415
    )
    assert (
        client.post(
            "/api/v1/check-in", content=b"{", headers={"content-type": "application/json"}
        ).status_code
        == 400
    )
    chunks = iter([b"x" * 17000, b"y" * 17000])
    assert (
        client.post(
            "/api/v1/check-in", content=chunks, headers={"content-type": "application/json"}
        ).status_code
        == 413
    )


@pytest.mark.parametrize("status", [409, 503])
def test_errors_are_sanitized(client, status):
    response = client.get(f"/failure/{status}")
    assert response.status_code == status
    assert "secret" not in response.text
    assert response.json()["error"]["trace_id"] == response.headers["x-trace-id"]


def test_required_attempt_uuid_and_batch():
    with pytest.raises(ValidationError):
        StartAttempt.model_validate({"offer_id": str(uuid4()), "from_firmware": body()["firmware"]})
    with pytest.raises(ValidationError):
        EventBatch(events=[])


@pytest.mark.parametrize(
    "value", ["http://example.org", "https://user@example.org", "https://example.org?q=x"]
)
def test_https_setting(value):
    with pytest.raises(ValidationError):
        Settings(public_base_url=value)


def test_config_has_no_disk_effects(tmp_path):
    settings = Settings(public_base_url="https://ota.example.org", data_dir=tmp_path / "absent")
    assert not settings.data_dir.exists()
    assert firmware_url(settings, "id").startswith("https://ota.example.org/")
    for kwargs in [
        {"offer_ttl_seconds": 0},
        {"display_timezone": "missing-zone"},
        {"trusted_proxy_ips": "*"},
    ]:
        with pytest.raises(ValidationError):
            Settings(public_base_url="https://ota.example.org", **kwargs)
