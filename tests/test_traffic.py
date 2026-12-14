"""Traffic isolation and credential-free application/server diagnostics."""

import json
import logging
import sys
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.errors import install_api_contract
from app.safe_logging import SafeJSONFormatter, logging_config
from app.traffic import RateLimiter


def traffic_app(**overrides):
    app = FastAPI()
    app.state.settings = Settings(public_base_url="https://ota.test", **overrides)
    install_api_contract(app)

    @app.get("/files/{release_id}")
    def file(release_id: str, request: Request):
        request.state.release_id = release_id
        return {"ok": True}

    @app.post("/api/v1/check-in")
    def checkin():
        return {"ok": True}

    @app.get("/health/live")
    def health():
        return {"ok": True}

    @app.get("/broken")
    def broken():
        raise RuntimeError("CONTROL_SECRET_123 authorization cookie body")

    return app


def test_general_checkin_and_probe_budgets_are_independent():
    app = traffic_app(request_rate_limit=1, checkin_rate_limit=2)
    with TestClient(app) as client:
        assert client.get("/files/one").status_code == 200
        denied = client.get("/files/two")
        assert denied.status_code == 429
        assert int(denied.headers["Retry-After"]) > 0
        assert denied.json()["error"]["trace_id"] == denied.headers["X-Trace-ID"]
        assert client.get("/health/live").status_code == 200
        assert client.post("/api/v1/check-in", json={}).status_code == 200
        assert client.post("/api/v1/check-in", json={}).status_code == 200
        assert client.post("/api/v1/check-in", json={}).status_code == 429


def test_bounded_clients_expire_without_consuming_checkin_capacity():
    now = [0.0]
    limiter = RateLimiter(
        Settings(
            public_base_url="https://ota.test",
            request_rate_limit=1,
            request_rate_window_seconds=10,
            max_rate_limit_clients=1,
        ),
        clock=lambda: now[0],
    )
    assert limiter.retry_after("first", "general") is None
    assert limiter.retry_after("second", "general") == 10
    assert limiter.retry_after("second", "checkin") is None
    now[0] = 9.1
    assert limiter.retry_after("first", "general") == 1
    now[0] = 10
    assert limiter.retry_after("second", "general") is None
    assert len(limiter.budgets["general"]) == 1


def test_untrusted_forwarded_headers_do_not_bypass_peer_limit():
    with TestClient(traffic_app(request_rate_limit=1)) as client:
        assert client.get("/files/a", headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 200
        assert client.get("/files/a", headers={"X-Forwarded-For": "192.0.2.2"}).status_code == 429


def test_json_logs_sanitize_paths_headers_bodies_and_exceptions(caplog):
    caplog.set_level(logging.INFO, logger="ota.access")
    secret = "CONTROL_SECRET_123"
    release_id = str(uuid4())
    with TestClient(traffic_app()) as client:
        response = client.get(
            f"/files/{release_id}?token={secret}",
            headers={
                "Authorization": f"Bearer {secret}",
                "Cookie": f"session={secret}",
                "X-Trace-ID": secret,
            },
        )
        assert response.status_code == 200
        assert client.get(f"/unknown/{secret}").status_code == 404
        assert (
            client.post(
                "/api/v1/check-in", content=secret, headers={"Content-Type": "application/json"}
            ).status_code
            == 200
        )
        assert client.get("/broken").status_code == 500
    records = [r for r in caplog.records if r.name == "ota.access"]
    formatter = SafeJSONFormatter()
    rendered = [formatter.format(record) for record in records]
    assert secret not in "\n".join(rendered)
    summaries = [json.loads(line) for line in rendered]
    assert summaries[0]["path"] == "/files/{release_id}"
    assert summaries[0]["release_id"] == release_id
    assert summaries[0]["trace_id"] == response.headers["X-Trace-ID"]
    assert summaries[0]["timestamp"].endswith("+00:00")
    assert summaries[1]["path"] == "<unmatched>"
    assert summaries[-1]["status"] == 500
    assert all(item["latency_ms"] >= 0 for item in summaries)


def test_server_logging_never_formats_third_party_messages_or_tracebacks():
    try:
        raise RuntimeError("CONTROL_SECRET_123")
    except RuntimeError:
        record = logging.LogRecord(
            "uvicorn.error",
            logging.ERROR,
            __file__,
            1,
            "Request %s",
            ("CONTROL_SECRET_123",),
            sys.exc_info(),
        )
    result = SafeJSONFormatter().format(record)
    assert "CONTROL_SECRET_123" not in result
    assert json.loads(result)["event"] == "server_error"
    config = logging_config()
    assert config["loggers"]["uvicorn.access"]["handlers"] == []
    assert config["root"]["handlers"] == ["console"]


@pytest.mark.parametrize(
    "name",
    [
        "request_rate_limit",
        "checkin_rate_limit",
        "request_rate_window_seconds",
        "max_rate_limit_clients",
    ],
)
def test_rate_settings_must_be_positive(name):
    with pytest.raises(ValidationError):
        Settings(public_base_url="https://ota.test", **{name: 0})


def test_real_validation_errors_and_authenticated_ids_are_sanitized(station, caplog):
    client, _database, _clock, device_id, _release_id = station
    caplog.set_level(logging.INFO, logger="ota.access")
    secret = "CONTROL_SECRET_123"
    malformed = client.post(
        "/api/v1/check-in", content=secret, headers={"Content-Type": "application/json"}
    )
    assert malformed.status_code == 400
    invalid = client.post("/api/v1/check-in", json={"request_id": secret})
    assert invalid.status_code == 422
    accepted = client.post(
        "/api/v1/check-in",
        json={
            "request_id": str(uuid4()),
            "firmware": {"build": 1, "sha256": "a" * 64},
            "ota_slot_size": 1024,
            "events": [],
            "reset_reason": "deep_sleep",
        },
    )
    assert accepted.status_code == 200
    records = [r for r in caplog.records if r.name == "ota.access"]
    rendered = [SafeJSONFormatter().format(record) for record in records]
    assert secret not in "\n".join(rendered)
    assert json.loads(rendered[-1])["device_id"] == device_id
