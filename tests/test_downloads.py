import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import BoundedSemaphore, Event
from uuid import uuid4

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

from app.config import Settings
from app.db import Database
from app.db.models import Attempt, Deployment, Device, DownloadRequest, Offer, Release
from app.downloads import CHUNK_SIZE, FirmwareReadError, FirmwareResponse
from app.main import create_app
from app.security.device import device_token_digest, new_device_token


@pytest.fixture
def transfers(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    clock = [datetime(2026, 12, 14, tzinfo=UTC)]
    app = create_app(settings, clock=lambda: clock[0])
    compatibility = {
        "product": "station",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "prod",
    }
    stations = []
    content = b"firmware\x00\xff" * 20000
    digest = hashlib.sha256(content).hexdigest()
    with database.session() as db, db.begin():
        for build in (2, 3):
            token = new_device_token()
            device = Device(
                name=str(build), token_digest=device_token_digest(token), **compatibility
            )
            release = Release(
                build=build,
                version=str(build),
                artifact_sha256=digest,
                size=len(content),
                storage_key=f"{digest}.bin",
                **compatibility,
            )
            db.add_all([device, release])
            db.flush()
            deployment = Deployment(device_id=device.id, release_id=release.id)
            db.add(deployment)
            db.flush()
            offer = Offer(
                deployment_id=deployment.id,
                expires_at=clock[0] + timedelta(minutes=10),
                manifest={},
            )
            db.add(offer)
            db.flush()
            attempt = Attempt(
                offer_id=offer.id,
                deployment_id=deployment.id,
                device_id=device.id,
                body_digest="digest",
                from_firmware={"build": 1, "sha256": "a" * 64},
                to_firmware={"build": build, "sha256": digest},
                started_at=clock[0],
                last_activity_at=clock[0],
            )
            db.add(attempt)
            db.flush()
            stations.append(
                {
                    "device": device.id,
                    "release": release.id,
                    "deployment": deployment.id,
                    "attempt": attempt.id,
                    "token": token,
                }
            )
    with TestClient(app, base_url="https://ota.test") as client:
        artifact = settings.firmware_dir / f"{digest}.bin"
        artifact.write_bytes(content)
        yield client, database, clock, stations, artifact, content
    database.dispose()


def get_firmware(client, station, *, release=None, attempt=None, headers=None):
    return client.get(
        f"/api/v1/releases/{release or station['release']}/firmware",
        params={"attempt_id": attempt or station["attempt"]},
        headers={"Authorization": f"Bearer {station['token']}", **(headers or {})},
    )


def test_whole_artifact_range_retry_and_diagnostics(transfers):
    client, database, clock, stations, _artifact, content = transfers
    station = stations[0]
    clock[0] += timedelta(seconds=5)
    for _ in range(2):
        response = get_firmware(
            client, station, headers={"Range": "bytes=1-3", "Accept-Encoding": "gzip"}
        )
        assert response.status_code == 200
        assert response.content == content
        assert response.headers["content-length"] == str(len(content))
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["etag"] == f'"{hashlib.sha256(content).hexdigest()}"'
        assert response.headers["cache-control"] == "private, no-store"
        assert "content-encoding" not in response.headers
        assert "content-range" not in response.headers
    with database.session() as db:
        downloads = list(db.scalars(select(DownloadRequest)))
        assert len(downloads) == 2
        assert all(d.http_status == 200 and d.bytes_sent == len(content) for d in downloads)
        assert all(d.finished_at == clock[0] for d in downloads)
        assert db.get(Attempt, station["attempt"]).last_activity_at == clock[0]
        assert db.get(Attempt, station["attempt"]).status == "started"
        assert db.get(Device, station["device"]).last_confirmed_release_id is None


def test_attempt_and_release_are_scoped_to_station(transfers):
    client, database, _clock, (first, second), _artifact, _content = transfers
    assert get_firmware(client, first, attempt=second["attempt"]).status_code == 404
    assert get_firmware(client, first, release=second["release"]).status_code == 404
    assert get_firmware(client, first, attempt=str(uuid4())).status_code == 404
    assert (
        client.get(
            f"/api/v1/releases/{first['release']}/firmware",
            headers={"Authorization": f"Bearer {first['token']}"},
        ).status_code
        == 422
    )
    assert get_firmware(client, first, headers={"Authorization": "Bearer bad"}).status_code == 401
    with database.session() as db:
        assert list(db.scalars(select(DownloadRequest))) == []


@pytest.mark.parametrize("block", ["cancel", "withdraw", "revoke", "closed", "missing", "snapshot"])
def test_new_transfer_rechecks_access_and_file(transfers, block):
    client, database, _clock, stations, artifact, _content = transfers
    station = stations[0]
    assert get_firmware(client, station).status_code == 200
    with database.session() as db, db.begin():
        if block == "cancel":
            db.get(Deployment, station["deployment"]).control_state = "cancelled"
        elif block == "withdraw":
            db.get(Release, station["release"]).state = "withdrawn"
        elif block == "revoke":
            db.get(Device, station["device"]).token_digest = None
        elif block == "closed":
            db.get(Attempt, station["attempt"]).status = "failed"
        elif block == "snapshot":
            db.get(Attempt, station["attempt"]).to_firmware = {"build": 99, "sha256": "c" * 64}
    if block == "missing":
        artifact.unlink()
    assert get_firmware(client, station).status_code == (401 if block == "revoke" else 404)
    with database.session() as db:
        assert len(list(db.scalars(select(DownloadRequest)))) == 1


def test_expired_attempt_is_committed_when_download_denied(transfers):
    client, database, clock, stations, _artifact, _content = transfers
    clock[0] += timedelta(minutes=30)
    assert get_firmware(client, stations[0]).status_code == 404
    with database.session() as db:
        assert db.get(Attempt, stations[0]["attempt"]).status == "unknown"
        assert list(db.scalars(select(DownloadRequest))) == []


def test_audit_failure_prevents_body_and_activity_commit(transfers):
    client, database, clock, stations, _artifact, content = transfers
    station = stations[0]
    original = clock[0]
    clock[0] += timedelta(seconds=5)

    def reject_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO download_requests"):
            raise OperationalError(statement, parameters, RuntimeError("audit unavailable"))

    event.listen(database.engine, "before_cursor_execute", reject_insert)
    # The route uses its own engine, so install the failure there as well.
    app_database = client.app.state.database
    event.listen(app_database.engine, "before_cursor_execute", reject_insert)
    try:
        response = get_firmware(client, station)
        assert response.status_code == 503
        assert response.headers["content-type"] == "application/json"
        assert response.content != content
    finally:
        event.remove(database.engine, "before_cursor_execute", reject_insert)
        event.remove(app_database.engine, "before_cursor_execute", reject_insert)
    with database.session() as db:
        assert list(db.scalars(select(DownloadRequest))) == []
        assert db.get(Attempt, station["attempt"]).last_activity_at == original
    assert get_firmware(client, station).status_code == 200


def test_disconnect_records_only_sent_bytes_and_never_confirmation(transfers):
    client, database, clock, stations, artifact, content = transfers
    station = stations[0]
    download_id = str(uuid4())
    with database.session() as db, db.begin():
        db.add(
            DownloadRequest(id=download_id, attempt_id=station["attempt"], requested_at=clock[0])
        )
    limiter = BoundedSemaphore(1)
    limiter.acquire()
    request = Request({"type": "http", "app": client.app})
    response = FirmwareResponse(
        request,
        download_id,
        artifact.open("rb"),
        len(content),
        hashlib.sha256(content).hexdigest(),
        limiter,
    )

    async def disconnect():
        bodies = 0

        async def send(message):
            nonlocal bodies
            if message["type"] == "http.response.body" and message.get("body"):
                bodies += 1
                if bodies == 2:
                    raise OSError("client disconnected")

        async def receive():
            await anyio.sleep_forever()

        from starlette.requests import ClientDisconnect

        with pytest.raises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    anyio.run(disconnect)
    assert response.file.closed
    assert limiter.acquire(blocking=False)
    with database.session() as db:
        download = db.get(DownloadRequest, download_id)
        assert download.http_status == 499
        assert download.bytes_sent == CHUNK_SIZE
        assert download.finished_at == clock[0]
        assert db.get(Attempt, station["attempt"]).status == "started"
        assert db.get(Device, station["device"]).last_confirmed_release_id is None


def test_running_stream_does_not_hold_transaction(transfers, monkeypatch):
    client, _database, _clock, stations, _artifact, _content = transfers
    started, release = Event(), Event()
    original = FirmwareResponse.stream_response

    async def blocked(self, send):
        started.set()
        await anyio.to_thread.run_sync(lambda: release.wait(5))
        await original(self, send)

    monkeypatch.setattr(FirmwareResponse, "stream_response", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(get_firmware, client, stations[0])
        assert started.wait(5)
        try:
            result = client.post(
                "/api/v1/check-in",
                headers={"Authorization": f"Bearer {stations[0]['token']}"},
                json={
                    "request_id": str(uuid4()),
                    "firmware": {"build": 1, "sha256": "a" * 64},
                    "events": [],
                    "ota_slot_size": 1024 * 1024,
                },
            )
            assert result.status_code == 200
        finally:
            release.set()
        assert pending.result().status_code == 200


def test_concurrent_download_limit_releases_slot(transfers, monkeypatch):
    client, database, _clock, stations, _artifact, _content = transfers
    client.app.state.settings.max_concurrent_downloads = 1
    started, release = Event(), Event()
    original = FirmwareResponse.stream_response

    async def blocked(self, send):
        started.set()
        await anyio.to_thread.run_sync(lambda: release.wait(5))
        await original(self, send)

    monkeypatch.setattr(FirmwareResponse, "stream_response", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(get_firmware, client, stations[0])
        assert started.wait(5)
        try:
            denied = get_firmware(client, stations[1])
            assert denied.status_code == 429
            assert denied.headers["retry-after"] == "1"
            with database.session() as db:
                assert len(list(db.scalars(select(DownloadRequest)))) == 1
        finally:
            release.set()
        assert pending.result().status_code == 200
    assert get_firmware(client, stations[1]).status_code == 200


def test_stream_read_failure_records_failure_and_releases_resources(transfers):
    client, database, clock, stations, artifact, content = transfers
    station = stations[0]
    download_id = str(uuid4())
    with database.session() as db, db.begin():
        db.add(
            DownloadRequest(id=download_id, attempt_id=station["attempt"], requested_at=clock[0])
        )
    limiter = BoundedSemaphore(1)
    limiter.acquire()
    request = Request({"type": "http", "app": client.app})
    response = FirmwareResponse(
        request,
        download_id,
        artifact.open("rb"),
        len(content) + 1,
        hashlib.sha256(content).hexdigest(),
        limiter,
    )

    async def truncated():
        async def send(message):
            pass

        async def receive():
            await anyio.sleep_forever()

        with pytest.raises(FirmwareReadError, match="truncated"):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    anyio.run(truncated)
    assert response.file.closed
    assert limiter.acquire(blocking=False)
    with database.session() as db:
        download = db.get(DownloadRequest, download_id)
        assert download.http_status == 500
        assert download.bytes_sent == len(content)
        assert download.finished_at == clock[0]
        assert db.get(Attempt, station["attempt"]).status == "started"


def test_final_audit_failure_leaves_durable_incomplete_request(transfers):
    client, database, _clock, stations, _artifact, content = transfers

    def reject_finalization(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE download_requests"):
            raise OperationalError(statement, parameters, RuntimeError("final audit unavailable"))

    app_database = client.app.state.database
    event.listen(app_database.engine, "before_cursor_execute", reject_finalization)
    try:
        response = get_firmware(client, stations[0])
        assert response.status_code == 200
        assert response.content == content
    finally:
        event.remove(app_database.engine, "before_cursor_execute", reject_finalization)
    with database.session() as db:
        download = db.scalar(select(DownloadRequest))
        assert download.finished_at is None
        assert download.http_status is None
        assert download.bytes_sent == 0
        assert db.get(Attempt, stations[0]["attempt"]).status == "started"
    assert get_firmware(client, stations[0]).status_code == 200
