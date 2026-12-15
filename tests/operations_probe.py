"""Run inside the isolated smoke project. Only standard library and server dependencies."""

import hashlib
import json
import socket
import ssl
import sys
import time
from datetime import UTC, datetime, timedelta
from http.client import HTTPSConnection
from uuid import uuid4

from app.config import Settings
from app.db import Database
from app.db.models import AdminSession, Deployment, Device, Release
from app.security.admin_commands import create_admin
from app.security.device import device_token_digest

MARKER = "secret-canary-do-not-log"
TOKEN = MARKER.ljust(43, "X")
FIRMWARE = b"ESP32-TEST-IMAGE" * 524288
SHA = hashlib.sha256(FIRMWARE).hexdigest()


def seed():
    settings = Settings()
    db = Database(settings)
    create_admin(db, "tester", MARKER)
    compatibility = {
        "product": "test",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }
    key = SHA + ".bin"
    (settings.firmware_dir / key).write_bytes(FIRMWARE)
    with db.session() as session, session.begin():
        device = Device(name="test", token_digest=device_token_digest(TOKEN), **compatibility)
        release = Release(
            build=43,
            version="1",
            artifact_sha256=SHA,
            size=len(FIRMWARE),
            storage_key=key,
            **compatibility,
        )
        session.add(
            AdminSession(
                id=hashlib.sha256(b"old-session").hexdigest(),
                credential_id=1,
                csrf_digest=SHA,
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        session.add_all([device, release])
        session.flush()
        session.add(Deployment(device_id=device.id, release_id=release.id))
    db.dispose()


def probe():
    context = ssl.create_default_context(cadata=sys.stdin.read())

    def request(path, data=None, *, slow=False):
        client = HTTPSConnection("caddy.localhost", context=context, timeout=10)
        if slow:
            client.connect()
            client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        headers = {
            "Authorization": "Bearer " + TOKEN,
            "Cookie": "probe=" + MARKER,
            "Accept-Encoding": "gzip",
            "Content-Type": "application/json",
        }
        client.request(
            "POST" if data is not None else "GET",
            path,
            data if isinstance(data, bytes) else json.dumps(data) if data else None,
            headers,
        )
        result = client.getresponse()
        if slow:
            assert result.status == 200 and result.read(1) == FIRMWARE[:1]
            return client, result
        with result:
            body = result.read()
        client.close()
        if result.status == 429:
            assert int(result.headers["Retry-After"]) > 0
        return result, body

    source = {"build": 42, "sha256": "a" * 64}

    def contact():
        return request(
            "/api/v1/check-in",
            {
                "request_id": str(uuid4()),
                "firmware": source,
                "ota_slot_size": len(FIRMWARE),
                "events": [],
            },
        )

    deadline = time.monotonic() + 15
    while True:
        try:
            if request("/health/ready")[0].status == 200:
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("TLS readiness")
        time.sleep(0.25)
    offer = json.loads(contact()[1])["ota"]
    identifier = str(uuid4())
    assert (
        request(
            "/api/v1/attempts",
            {"attempt_id": identifier, "offer_id": offer["offer_id"], "from_firmware": source},
        )[0].status
        == 201
    )
    url = f"/api/v1/releases/{offer['release_id']}/firmware?attempt_id={identifier}"
    client, stream = request(url, slow=True)
    try:
        assert request(url)[0].status == 429
        assert json.loads(contact()[1])["decision"] == "attempt_active"
    finally:
        stream.close()
        client.close()
    for _ in range(40):
        result, data = request(url)
        if result.status != 429:
            break
        time.sleep(0.1)
    assert result.status == 200 and "Content-Encoding" not in result.headers
    assert len(data) == int(result.headers["Content-Length"]) == len(FIRMWARE)
    assert hashlib.sha256(data).hexdigest() == offer["sha256"] == SHA
    assert (
        request(
            "/api/v1/ota-events",
            {
                "events": [
                    {
                        "attempt_id": identifier,
                        "sequence": 1,
                        "event_id": str(uuid4()),
                        "status": "confirmed",
                        "running_firmware": {"build": 43, "sha256": SHA},
                    }
                ]
            },
        )[0].status
        == 200
    )
    assert request("/api/v1/ota-events?secret=" + MARKER, MARKER.encode())[0].status == 400
    assert [contact()[0].status for _ in range(4)] == [200, 200, 200, 429]
    print(
        "TLS, limiter, parallel contact, disconnect recovery, SHA-256 and events OK",
        datetime.now(UTC),
    )


if __name__ == "__main__":
    if sys.argv[1] == "restored":
        from sqlalchemy import select

        from app.db.models import Attempt, DownloadRequest, OtaEvent

        db = Database(Settings())
        with db.session() as session:
            assert session.scalar(select(AdminSession.id)) is None
            assert session.scalars(select(Attempt.status)).one() == "confirmed"
            assert session.scalars(select(OtaEvent.status)).one() == "confirmed"
            downloads = session.scalars(select(DownloadRequest)).all()
            assert len(downloads) == 2
            assert any(
                row.http_status == 200 and row.bytes_sent == len(FIRMWARE) for row in downloads
            )
            assert (Settings().firmware_dir / (SHA + ".bin")).read_bytes() == FIRMWARE
        db.dispose()
        print("Restored confirmation, transfer audit and bytes OK")
    elif sys.argv[1] == "seed":
        seed()
    else:
        probe()
