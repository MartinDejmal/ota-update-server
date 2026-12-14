import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.db.models import AdminCredential
from app.main import create_app
from app.security.admin import COOKIE, protected_admin_router
from app.security.admin_commands import create_admin, reset_admin_password
from app.security.audit import record_admin_change


@pytest.fixture
def setup(tmp_path):
    settings = Settings(public_base_url="https://ota.test", data_dir=tmp_path)
    database = Database(settings)
    database.upgrade()
    create_admin(database, "admin", "a-long-test-password-123")
    time = [datetime.now(UTC)]
    app = create_app(settings, clock=lambda: time[0])
    router = protected_admin_router()

    @router.post("/probe")
    def probe():
        return {"success": True}

    @router.post("/mutate")
    def mutate(fail: bool = False):
        with app.state.database.session() as db, db.begin():
            db.get(AdminCredential, 1).username = "updated"
            audit = record_admin_change(
                db,
                actor="admin",
                action="test.update",
                object_type="admin_credentials",
                object_id="1",
            )
            if fail:
                audit.actor = None
        return {"success": True}

    app.include_router(router)
    with TestClient(app, base_url="https://ota.test") as client:
        yield client, database, time
    database.dispose()


def login(client, password="a-long-test-password-123"):
    page = client.get("/admin/login")
    csrf = re.search('name="csrf_token" value="([^"]+)"', page.text)[1]
    return client.post(
        "/admin/login",
        data={"username": "admin", "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def test_session_and_csrf(setup):
    client, _database, time = setup
    assert client.get("/admin").status_code == 401
    assert client.get("/api/v1/admin/openapi.json").status_code == 401
    assert client.post("/api/v1/admin/probe").status_code == 401
    response = login(client)
    assert response.status_code == 303
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]
    assert client.get("/admin").status_code == 200
    assert client.get("/api/v1/admin/openapi.json").status_code == 200
    assert client.post("/api/v1/admin/probe").status_code == 403
    csrf = client.cookies.get("__Host-ota_csrf")
    assert client.post("/api/v1/admin/probe", headers={"X-CSRF-Token": csrf}).status_code == 200
    old = client.cookies.get(COOKIE)
    assert login(client).status_code == 303
    assert client.cookies.get(COOKIE) != old
    assert client.get("/admin", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401
    csrf = client.cookies.get("__Host-ota_csrf")
    assert (
        client.post("/admin/logout", data={"csrf_token": csrf}, follow_redirects=False).status_code
        == 303
    )
    assert client.get("/admin").status_code == 401
    login(client)
    time[0] += timedelta(days=1)
    assert client.get("/admin").status_code == 401


def test_password_reset_revokes_session(setup):
    client, database, _time = setup
    login(client)
    reset_admin_password(database, "a-new-long-test-password-123")
    assert client.get("/admin").status_code == 401
    assert login(client).status_code == 401
    assert login(client, "a-new-long-test-password-123").status_code == 303


def test_login_protection_and_limit(setup):
    client, _database, time = setup
    assert (
        client.post("/admin/login", data={"username": "admin", "password": "anything"}).status_code
        == 403
    )
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    limited = login(client)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "300"
    time[0] += timedelta(seconds=301)
    assert login(client).status_code == 303


def test_audit_and_domain_change_are_atomic(setup):
    client, database, _time = setup
    assert client.get("/admin", headers={"Authorization": "Bearer device-token"}).status_code == 401
    login(client)
    csrf = client.cookies.get("__Host-ota_csrf")
    assert (
        client.post("/api/v1/admin/mutate?fail=true", headers={"X-CSRF-Token": csrf}).status_code
        == 500
    )
    with database.session() as db:
        assert db.get(AdminCredential, 1).username == "admin"
    assert client.post("/api/v1/admin/mutate", headers={"X-CSRF-Token": csrf}).status_code == 200
    with database.session() as db:
        assert db.get(AdminCredential, 1).username == "updated"
