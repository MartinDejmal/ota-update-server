"""Opt-in paired load probe; run from the repository root, outside pytest.

No network service except an ephemeral IPv4 loopback listener is contacted.
"""

import argparse
import asyncio
import ctypes
import hashlib
import json
import logging
import math
import multiprocessing
import os
import platform
import shutil
import socket
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import event, func, select

from app.config import Settings
from app.db import Database
from app.db.models import CheckIn, Deployment, Device, Release
from app.main import create_app
from app.mcp_server.auth import Auth
from app.mcp_server.context import READ_SCOPES
from app.security.device import device_token_digest, new_device_token

BASE = "https://ota.test"
COMPAT = {
    "product": "load-probe",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "test",
}
CONTENT = b"synthetic-load-probe-image" * 4096
SHA = hashlib.sha256(CONTENT).hexdigest()


def summary(values):
    ordered = sorted(values)
    return {
        "count": len(values),
        "p95": round(ordered[math.ceil(0.95 * len(values)) - 1], 3) if values else None,
        "max": round(max(values), 3) if values else None,
    }


def rss_bytes():
    if os.name == "nt":

        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
                (name, ctypes.c_size_t)
                for name in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        if not psapi.GetProcessMemoryInfo(
            kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.WorkingSetSize
    # Current resident pages, not lifetime high-water RSS.
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def seed(directory, count):
    settings = Settings(public_base_url=BASE, data_dir=directory)
    database = Database(settings)
    database.upgrade()
    token = new_device_token()
    with database.session() as db, db.begin():
        release = Release(
            build=2,
            version="2",
            artifact_sha256=SHA,
            size=len(CONTENT),
            storage_key=SHA + ".bin",
            **COMPAT,
        )
        device = Device(name="probe-station", token_digest=device_token_digest(token), **COMPAT)
        db.add_all([device, release])
        db.flush()
        db.add(Deployment(device_id=device.id, release_id=release.id))
        db.add_all(Device(name=f"synthetic-{i:05d}", **COMPAT) for i in range(count - 1))
        result = {"device": device.id, "release": release.id, "token": token}
    database.dispose()
    settings.firmware_dir.mkdir()
    (settings.firmware_dir / (SHA + ".bin")).write_bytes(CONTENT)
    return result


def serve(directory, policy, jwk, port, ready, stop, output):
    logging.basicConfig(level=logging.ERROR)
    settings = Settings(
        public_base_url=BASE,
        data_dir=Path(directory),
        mcp_mode="read",
        mcp_resource_url=BASE + "/mcp",
        mcp_issuer=BASE,
        mcp_jwks_url=BASE + "/keys",
        mcp_policy_file=Path(policy),
    )
    # Model a warm JWKS cache without making DNS/IdP availability a load variable.
    original = Auth.__init__

    def cached(self, configuration):
        original(self, configuration)
        self._keys = {"load": jwt.PyJWK.from_dict(jwk, algorithm="RS256")}
        self._expires = time.monotonic() + 3600

    Auth.__init__ = cached
    app = create_app(settings)
    waits, holds, resident = [], [], []
    held = {}
    engine = app.state.database.engine

    @event.listens_for(engine, "before_cursor_execute")
    def before(connection, cursor, statement, parameters, context, many):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            connection.info["probe_begin"] = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def after(connection, cursor, statement, parameters, context, many):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            now = time.perf_counter()
            waits.append((now - connection.info.pop("probe_begin")) * 1000)
            held[id(connection.connection.dbapi_connection)] = now

    # Dialect callbacks surround the actual DBAPI commit/rollback, including fsync.
    def instrument(method):
        original_method = getattr(engine.dialect, method)

        def finish(connection):
            try:
                return original_method(connection)
            finally:
                started = held.pop(id(getattr(connection, "dbapi_connection", connection)), None)
                if started is not None:
                    holds.append((time.perf_counter() - started) * 1000)

        setattr(engine.dialect, method, finish)

    instrument("do_commit")
    instrument("do_rollback")
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_config=None)
    )

    def watch():
        while not server.started and not stop.is_set():
            time.sleep(0.01)
        ready.set()
        while not stop.wait(0.05):
            resident.append(rss_bytes() / 1048576)
        server.should_exit = True

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        server.run()
    finally:
        stop.set()
        watcher.join(5)
        Path(output).write_text(
            json.dumps(
                {
                    "db_begin_wait_ms": summary(waits),
                    "db_writer_hold_ms": summary(holds),
                    "server_rss_mib": summary(resident),
                }
            )
        )


def contact():
    return {
        "request_id": str(uuid4()),
        "firmware": {"build": 1, "sha256": "a" * 64},
        "ota_slot_size": 1048576,
        "events": [],
    }


async def exercise(port, fixture, tokens, seconds, saturated):
    statuses, busy, latencies, schedule_lag = Counter(), Counter(), [], []
    failures = []
    start = time.perf_counter()
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        trust_env=False,
        headers={"Host": "ota.test"},
        timeout=10,
        limits=httpx.Limits(max_connections=30),
    ) as client:
        auth = {"Authorization": "Bearer " + fixture["token"]}
        # A distinct warm-up contact in both arms establishes an offer.
        warm = await client.post("/api/v1/check-in", headers=auth, json=contact())
        warm.raise_for_status()
        assert warm.json()["decision"] == "offered"
        start = time.perf_counter()

        async def checkins():
            for i in range(round(seconds * 5)):
                due = start + i / 5
                await asyncio.sleep(max(0, due - time.perf_counter()))
                schedule_lag.append(max(0, time.perf_counter() - due) * 1000)
                began = time.perf_counter()
                try:
                    response = await client.post("/api/v1/check-in", headers=auth, json=contact())
                    statuses[str(response.status_code)] += 1
                    if response.status_code != 200 or response.json()["decision"] not in {
                        "offered",
                        "attempt_active",
                    }:
                        failures.append("checkin_failed")
                except httpx.HTTPError:
                    statuses["transport_error"] += 1
                    failures.append("checkin_transport_error")
                latencies.append((time.perf_counter() - began) * 1000)

        async def flood(worker):
            turn = 0
            while time.perf_counter() - start < seconds:
                token = tokens[(worker + 8 * turn) % len(tokens)]
                body = {
                    "jsonrpc": "2.0",
                    "id": worker,
                    "method": "tools/call",
                    "params": {"name": "ota_devices_list", "arguments": {"limit": 50}},
                }
                headers = {
                    "Authorization": "Bearer " + token,
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                }
                try:
                    response = await client.post("/mcp", headers=headers, json=body)
                    busy[str(response.status_code)] += 1
                    if response.status_code == 429:
                        if not response.headers.get("retry-after", "").isdigit():
                            failures.append("missing_retry_after")
                        busy[response.json()["error"]["code"]] += 1
                    elif response.status_code != 200 or response.json().get("result", {}).get(
                        "isError", True
                    ):
                        failures.append("mcp_unexpected_error")
                except httpx.HTTPError:
                    busy["transport_error"] += 1
                    failures.append("mcp_transport_error")
                turn += 1
                await asyncio.sleep(max(0, start + turn / 3 - time.perf_counter()))

        # Start distribution halfway through the paired measurement window.
        async def ota():
            await asyncio.sleep(seconds / 2)
            attempt = str(uuid4())
            response = await client.post(
                "/api/v1/attempts",
                headers=auth,
                json={
                    "attempt_id": attempt,
                    "offer_id": warm.json()["ota"]["offer_id"],
                    "from_firmware": contact()["firmware"],
                },
            )
            assert response.status_code == 201, response.status_code
            response = await client.get(
                f"/api/v1/releases/{fixture['release']}/firmware",
                headers=auth,
                params={"attempt_id": attempt},
            )
            assert (
                response.status_code == 200 and hashlib.sha256(response.content).hexdigest() == SHA
            )
            return {
                "attempt_status": 201,
                "download_status": response.status_code,
                "bytes": len(response.content),
                "sha256_matches": True,
            }

        outcomes = await asyncio.gather(
            checkins(), *(flood(i) for i in range(8) if saturated), ota()
        )
        distribution = outcomes[-1]
    return {
        "checkin_http": dict(statuses),
        "checkin_latency_ms": summary(latencies),
        "scheduler_lag_ms": summary(schedule_lag),
        "mcp_http_and_429_codes": dict(busy),
        "ota": distribution,
        "failures": failures,
    }


def run_arm(root, name, template, fixture, policy, jwk, tokens, seconds):
    directory = root / name
    shutil.copytree(template, directory)
    ready, stop = multiprocessing.Event(), multiprocessing.Event()
    output = root / (name + "-metrics.json")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = multiprocessing.Process(
        target=serve, args=(str(directory), str(policy), jwk, port, ready, stop, str(output))
    )
    process.start()
    try:
        if not ready.wait(30) or not process.is_alive():
            raise RuntimeError("Isolated server did not start")
        result = asyncio.run(exercise(port, fixture, tokens, seconds, name == "saturated"))
    finally:
        stop.set()
        process.join(15)
        if process.is_alive():
            process.terminate()
            process.join(5)
    if process.exitcode != 0:
        raise RuntimeError(f"Isolated server exited {process.exitcode}")
    result.update(json.loads(output.read_text()))
    database = Database(Settings(public_base_url=BASE, data_dir=directory))
    with database.session() as db:
        result["persisted_checkins"] = db.scalar(select(func.count()).select_from(CheckIn))
    database.dispose()
    assert result["persisted_checkins"] == round(seconds * 5) + 1
    assert not result["failures"], result["failures"]
    if name == "saturated":
        assert result["mcp_http_and_429_codes"].get("429", 0) > 0
        assert result["mcp_http_and_429_codes"].get("200", 0) > 0
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=20, choices=range(5, 23), metavar="5..22")
    parser.add_argument("--devices", type=int, default=1000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.devices < 50:
        parser.error("--devices must be at least 50")
    with tempfile.TemporaryDirectory(prefix="ota-mcp-load-") as temporary:
        root = Path(temporary)
        fixture = seed(root / "seed", args.devices)
        subjects = [f"load-{i}" for i in range(16)]
        policy = root / "policy.json"
        policy.write_text(
            json.dumps(
                {
                    "clients": {
                        "load": {
                            "subjects": subjects,
                            "scopes": sorted(READ_SCOPES),
                            "products": "*",
                            "device_ids": "*",
                        }
                    }
                }
            )
        )
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "load"}
        now = int(time.time())
        tokens = [
            jwt.encode(
                {
                    "sub": subject,
                    "client_id": "load",
                    "aud": BASE + "/mcp",
                    "iss": BASE,
                    "iat": now,
                    "exp": now + 600,
                    "scope": " ".join(sorted(READ_SCOPES)),
                },
                key,
                algorithm="RS256",
                headers={"kid": "load", "typ": "at+jwt"},
            )
            for subject in subjects
        ]
        result = {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "seconds_per_arm": args.seconds,
            "devices": args.devices,
            "checkins_per_second": 5,
            "mcp_offered_per_second": 24,
            "mcp_workers": 8,
            "mcp_subjects": 16,
        }
        for name in ("idle", "saturated"):
            result[name] = run_arm(
                root, name, root / "seed", fixture, policy, jwk, tokens, args.seconds
            )
        result["checkin_p95_ratio"] = round(
            result["saturated"]["checkin_latency_ms"]["p95"]
            / result["idle"]["checkin_latency_ms"]["p95"],
            3,
        )
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    # python -m tests.mcp_load is intentionally outside pytest collection.
    main()
