"""An MCP proposal becomes a usable station only through explicit web approval."""

import os
import socket
import time
from pathlib import Path
from threading import Thread
from uuid import uuid4

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_change_web import change_settings, proposal

from app.main import create_app
from app.security.admin_commands import create_admin


@pytest.fixture
def change_browser(tmp_path):
    with sync_playwright() as pw:
        channel = os.environ.get("OTA_BROWSER_CHANNEL")
        if not channel and not Path(pw.chromium.executable_path).exists():
            if os.environ.get("CI"):
                pytest.fail("Install Chromium or set OTA_BROWSER_CHANNEL=chrome")
            pytest.skip("Install Chromium or set OTA_BROWSER_CHANNEL=chrome")
        browser = pw.chromium.launch(channel=channel)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            base = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(change_settings(tmp_path))
            app.state.database.upgrade()
            create_admin(app.state.database, "admin", "browser-test-only")
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and time.monotonic() < deadline
                    time.sleep(0.02)
                page = browser.new_page(base_url=base)
                page.set_default_timeout(6000)
                page.on("dialog", lambda dialog: dialog.accept())
                yield page, app, base
            finally:
                server.should_exit = True
                thread.join(10)
                browser.close()


def test_propose_approve_activate_and_revoke(change_browser):
    page, app, base = change_browser
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    identifier = proposal(app)
    page.goto("/admin/login")
    page.locator("[name=username]").fill("admin")
    page.locator("[name=password]").fill("browser-test-only")
    page.locator("form button").click()
    page.wait_for_url(base + "/admin")
    page.get_by_role("link", name="Návrhy změn", exact=True).click()
    page.get_by_role("link", name=identifier, exact=True).click()
    expect(page.locator("#change-status")).to_have_text("pending")
    expect(page.locator("main img")).to_have_count(0)
    expect(page.locator("main")).to_contain_text("<script>reason</script>")
    endpoint = f"/api/v1/admin/changes/{identifier}/approve"
    assert page.request.post(endpoint, data={}).status == 403
    with page.expect_response(base + endpoint) as approval:
        page.get_by_role("button", name="Schválit změnu", exact=True).click()
    assert approval.value.status == 200 and approval.value.request.method == "POST"
    expect(page.locator("#change-status")).to_have_text("applied")
    page.get_by_role("link", name="Výsledná stanice:").click()
    device_id = page.url.rsplit("/", 1)[1]
    page.locator("#rotate-token").click()
    token = page.locator("[data-token]").inner_text()
    checkin = {
        "request_id": str(uuid4()),
        "firmware": {"build": 1, "sha256": "a" * 64},
        "ota_slot_size": 1048576,
        "events": [],
    }
    with httpx.Client(
        base_url=base, headers={"Authorization": "Bearer " + token}, trust_env=False
    ) as station:
        assert station.post("/api/v1/check-in", json=checkin).status_code == 200
        revoke = proposal(app, "device.revoke_token", {"device_id": device_id})
        page.goto("/admin/changes/" + revoke)
        expect(page.locator("main")).to_contain_text(device_id)
        page.get_by_role("button", name="Schválit změnu", exact=True).click()
        expect(page.locator("#change-status")).to_have_text("applied")
        checkin["request_id"] = str(uuid4())
        assert station.post("/api/v1/check-in", json=checkin).status_code == 401
    rejected = proposal(app)
    page.goto("/admin/changes/" + rejected)
    page.get_by_role("button", name="Zamítnout změnu", exact=True).click()
    expect(page.locator("#notice")).to_contain_text("Vyplňte důvod")
    page.locator("[name=reason]").fill("Not required")
    page.get_by_role("button", name="Zamítnout změnu", exact=True).click()
    expect(page.locator("#change-status")).to_have_text("rejected")
    page.get_by_role("button", name="Odhlásit se", exact=True).click()
    page.wait_for_url(base + "/admin/login")
    assert page.request.get("/admin/changes").status == 401
    assert errors == []
