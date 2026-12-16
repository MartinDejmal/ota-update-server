import base64
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.db.models import AdminAudit, Release
from app.firmware.catalog import release_availability
from app.main import create_app
from app.security.admin_commands import create_admin


@pytest.fixture
def catalog(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    create_admin(database, "owner", "password-for-tests")
    app = create_app(settings)
    with TestClient(app, base_url="https://ota.test") as client:
        page = client.get("/admin/login")
        csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
        client.post(
            "/admin/login",
            data={"username": "owner", "password": "password-for-tests", "csrf_token": csrf},
        )
        yield client, database, settings
    database.dispose()


def insert_release(database, settings, build=1):
    release = Release(
        id=str(uuid4()),
        product="meteo",
        hardware_revision="v1",
        chip="esp32",
        ota_layout="ab",
        signing_profile="test",
        build=build,
        version=f"v{build}",
        artifact_sha256=f"{build:064x}",
        size=4,
        storage_key=f"{build:064x}.bin",
        notes="original",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    (settings.firmware_dir / release.storage_key).write_bytes(b"data")
    with database.session() as db, db.begin():
        db.add(release)
    return release


def test_stable_paging_and_filter(catalog):
    client, database, settings = catalog
    releases = [insert_release(database, settings, i) for i in range(1, 4)]
    found = []
    cursor = None
    while True:
        params = {"limit": 1, "product": "meteo", "hardware_revision": "v1"}
        if cursor:
            params["cursor"] = cursor
        response = client.get("/api/v1/admin/releases", params=params)
        assert response.status_code == 200
        body = response.json()
        found.extend(r["id"] for r in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert found == sorted([r.id for r in releases], reverse=True)
    assert client.get("/api/v1/admin/releases?cursor=broken").status_code == 422
    assert client.get("/api/v1/admin/releases?limit=101").status_code == 422
    assert client.get("/api/v1/admin/releases?product=other").json()["items"] == []


def test_notes_withdrawal_and_missing_file(catalog):
    client, database, settings = catalog
    release = insert_release(database, settings)
    headers = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}
    path = f"/api/v1/admin/releases/{release.id}"
    assert client.patch(path, json={"notes": "updated"}).status_code == 403
    assert client.patch(path, json={"build": 9}, headers=headers).status_code == 422
    assert (
        client.patch(path, json={"notes": "updated"}, headers=headers).json()["notes"] == "updated"
    )
    (settings.firmware_dir / release.storage_key).unlink()
    detail = client.get(path).json()
    assert detail["state"] == "available" and detail["availability"] == "missing"
    for _ in range(2):
        result = client.post(path + "/withdraw", json={"reason": "bad image"}, headers=headers)
        assert result.status_code == 200
        assert result.json()["availability"] == "withdrawn"
    with database.session() as db:
        logs = list(db.scalars(select(AdminAudit).where(AdminAudit.object_id == release.id)))
        assert [x.action for x in logs] == ["release.notes", "release.withdraw"]
        assert logs[-1].reason == "bad image"
    client.cookies.clear()
    assert client.get(path).status_code == 401


def test_concurrent_withdrawal_has_one_audit(catalog):
    client, database, settings = catalog
    release = insert_release(database, settings)
    headers = {"X-CSRF-Token": client.cookies.get("__Host-ota_csrf")}

    def withdraw():
        return client.post(
            f"/api/v1/admin/releases/{release.id}/withdraw",
            json={"reason": "stop"},
            headers=headers,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: withdraw(), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json()["withdrawn_at"] == results[1].json()["withdrawn_at"]
    with database.session() as db:
        assert (
            len(list(db.scalars(select(AdminAudit).where(AdminAudit.action == "release.withdraw"))))
            == 1
        )
    assert (settings.firmware_dir / release.storage_key).read_bytes() == b"data"


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        [1, 7, 9],
        [1, "2026-01-01", "broken"],
        [1, "2026-01-01T00:00:00Z", 4],
        [1, "0001-01-01T00:00:00+23:59", "99a42a73-22ef-4b40-aac9-a2bb80bc33b6"],
    ],
)
def test_cursor_invalid_values(catalog, data):
    client, _, _ = catalog
    cursor = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    assert client.get("/api/v1/admin/releases", params={"cursor": cursor}).status_code == 422


def test_unsafe_storage_key_cannot_reference_other_file(catalog):
    _client, database, settings = catalog
    release = insert_release(database, settings)
    release.storage_key = "../ota.sqlite"
    assert release_availability(settings.firmware_dir, release) == "invalid"


def test_catalog_services_rollback_and_explicit_actor(catalog):
    from app.services import Actor, write_transaction
    from app.services.catalog import patch_release, withdraw_release

    _client, database, settings = catalog
    release = insert_release(database, settings)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="rollback"), write_transaction(database) as db:
        patch_release(db, release.id, notes="changed", actor=Actor("operator"), now=now)
        withdraw_release(db, release.id, reason="stop", actor=Actor("operator"), now=now)
        raise RuntimeError("rollback")
    with database.session() as db:
        assert db.get(Release, release.id).notes == "original"
        assert db.get(Release, release.id).state == "available"
        assert db.scalar(select(AdminAudit).where(AdminAudit.object_id == release.id)) is None
    with write_transaction(database) as db:
        patch_release(db, release.id, notes="changed", actor=Actor("operator"), now=now)
        patch_release(db, release.id, notes="changed", actor=Actor("operator"), now=now)
        withdraw_release(db, release.id, reason="stop", actor=Actor("operator"), now=now)
        withdraw_release(db, release.id, reason="stop", actor=Actor("operator"), now=now)
    with database.session() as db:
        logs = list(db.scalars(select(AdminAudit).where(AdminAudit.object_id == release.id)))
        assert [log.action for log in logs] == ["release.notes", "release.withdraw"]
        assert all(log.actor == "operator" and log.received_at == now for log in logs)
        assert logs[-1].reason == "stop"
        assert db.get(Release, release.id).withdrawn_at == now
