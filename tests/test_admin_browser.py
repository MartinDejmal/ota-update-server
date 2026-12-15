"""Exercise browser forms and a simulated station against a live loopback server."""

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
from test_firmware_upload import image_bytes

from app.config import Settings
from app.main import create_app
from app.security.admin_commands import create_admin


@pytest.fixture
def browser_page(tmp_path):
    with sync_playwright() as pw:
        channel = os.environ.get("OTA_BROWSER_CHANNEL")
        if not channel and not Path(pw.chromium.executable_path).exists():
            if os.environ.get("CI"):
                pytest.fail("Install Chromium with uv run playwright install chromium")
            pytest.skip("Install Chromium or set OTA_BROWSER_CHANNEL=chrome")
        browser = pw.chromium.launch(channel=channel)
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                base = f"http://127.0.0.1:{sock.getsockname()[1]}"
                app = create_app(Settings(data_dir=tmp_path, public_base_url="https://ota.test"))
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
                    yield page, base
                finally:
                    server.should_exit = True
                    thread.join(10)
        finally:
            browser.close()


def fill(form, values):
    for key, value in values.items():
        form.locator(f'[name="{key}"]').fill(value)


def test_admin_workflow(browser_page):
    page, base = browser_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("/admin/login")
    fill(page, {"username": "admin", "password": "browser-test-only"})
    page.locator("form button").click()
    page.wait_for_url(base + "/admin")
    expect(page.locator('[data-counter="offline"]')).to_have_text("0")
    profile = {
        "product": "meteo",
        "hardware_revision": "v1",
        "chip": "esp32",
        "ota_layout": "ab",
        "signing_profile": "test",
    }
    registration = page.locator("#register-device")
    name = "Station <b>42</b>"
    fill(registration, dict(profile, name=name))
    registration.locator("button").click()
    token = page.locator("[data-token]").inner_text()
    assert len(token) == 43
    page.reload()
    expect(page.locator("#device-list a")).to_have_count(1)
    expect(page.locator("#device-list a")).to_have_text(name)
    assert token not in page.content()
    assert (
        page.request.post("/api/v1/admin/devices", data=dict(profile, name="denied")).status == 403
    )
    page.locator("#device-list a").click()
    expect(page.locator("#history")).to_contain_text("žádné záznamy")
    device_url = page.url
    device_id = device_url.split("/")[-1]
    page.locator("#rotate-token").click()
    rotated = page.locator("[data-token]").inner_text()
    assert rotated != token
    page.reload()
    assert rotated not in page.content()
    token = rotated
    page.locator("nav a[href='/admin/releases']").click()
    upload = page.locator("#release-upload")
    fill(upload, dict(profile, build="43", version="1.0"))
    upload.locator("[name=file]").set_input_files(
        {"name": "fw.bin", "mimeType": "application/octet-stream", "buffer": image_bytes()}
    )
    upload.locator("button").click()
    notes = page.locator("#release-notes")
    notes.locator("textarea").fill("Updated notes")
    notes.locator("button").click()
    expect(page.locator("#notice")).to_contain_text("uloženy")
    release_url = page.url
    page.get_by_text("Přiřadit stanici", exact=True).click()
    page.locator("#deployment-device").select_option(device_id)
    page.locator("#assign-release").click()
    detail = page.locator("#deployment-detail")
    detail.locator("input[name=reason]").fill("Test zrušení")
    detail.locator("[value=cancel]").click()
    expect(detail).to_contain_text("Zrušeno")
    page.locator("#assign-release").click()
    expect(detail).to_contain_text("Aktivní")
    with httpx.Client(
        base_url=base, headers={"Authorization": "Bearer " + token}, trust_env=False
    ) as station:
        source = {"build": 42, "sha256": "a" * 64}
        body = {
            "request_id": str(uuid4()),
            "firmware": source,
            "ota_slot_size": 1048576,
            "events": [],
        }
        offer = station.post("/api/v1/check-in", json=body).raise_for_status().json()["ota"]
        attempt = str(uuid4())
        station.post(
            "/api/v1/attempts",
            json={"attempt_id": attempt, "offer_id": offer["offer_id"], "from_firmware": source},
        ).raise_for_status()
        assert (
            station.get(
                f"/api/v1/releases/{offer['release_id']}/firmware", params={"attempt_id": attempt}
            ).content
            == image_bytes()
        )
        failure = {
            "event_id": str(uuid4()),
            "attempt_id": attempt,
            "status": "failed",
            "error_code": "signature_invalid",
            "sequence": 1,
            "running_firmware": source,
        }
        station.post("/api/v1/ota-events", json={"events": [failure]}).raise_for_status()
        page.reload()
        expect(detail).to_contain_text("Další pokusy jsou blokovány")
        detail.locator("input[name=reason]").fill("Checked signing key")
        detail.locator("[value=retry]").click()
        expect(detail).to_contain_text("Bez blokace")
        offer = (
            station.post("/api/v1/check-in", json=dict(body, request_id=str(uuid4())))
            .raise_for_status()
            .json()["ota"]
        )
        attempt = str(uuid4())
        station.post(
            "/api/v1/attempts",
            json={"attempt_id": attempt, "offer_id": offer["offer_id"], "from_firmware": source},
        ).raise_for_status()
        target = {"build": 43, "sha256": offer["sha256"]}
        event = {
            "event_id": str(uuid4()),
            "attempt_id": attempt,
            "status": "confirmed",
            "sequence": 1,
            "running_firmware": target,
        }
        station.post(
            "/api/v1/check-in",
            json=dict(body, request_id=str(uuid4()), firmware=target, events=[event]),
        ).raise_for_status()
        page.goto(device_url)
        expect(page.locator("#history")).to_contain_text("Instalace potvrzena")
        expect(page.locator("#history")).to_contain_text("Přenos dokončen")
        expect(page.locator("#history")).to_contain_text("42 → 43")
        page.locator("#history select").select_option("ota_event")
        page.locator("#history button").click()
        expect(page.locator("#history tbody tr")).to_have_count(2)
        page.locator("#revoke-token").click()
        expect(page.locator("#token-state")).to_contain_text("odvolán")
        assert station.post("/api/v1/check-in", json=body).status_code == 401
    page.goto(release_url)
    expect(page.locator("#release-notes textarea")).to_have_value("Updated notes")
    page.locator("#release-withdraw input").fill("End of pilot")
    page.locator("#release-withdraw button").click()
    expect(page.locator("#release-summary")).to_contain_text("Stažené z nabídky")
    page.locator("header button").click()
    page.wait_for_url(base + "/admin/login")
    assert not errors
