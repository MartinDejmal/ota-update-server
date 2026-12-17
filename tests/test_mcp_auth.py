"""Synthetic OAuth access tokens never represent a production identity."""

import asyncio
import hashlib
import json
import secrets
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from app.config import Settings
from app.errors import APIError
from app.mcp_server.auth import Auth


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def settings(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "clients": {
                    "pilot": {
                        "subjects": ["operator"],
                        "scopes": ["ota:devices:read", "ota:devices:create"],
                        "products": ["sen66"],
                        "device_ids": ["device-1"],
                    }
                }
            }
        )
    )
    return Settings(
        public_base_url="https://ota.test",
        mcp_mode="read",
        mcp_resource_url="https://ota.test/mcp",
        mcp_issuer="https://idp.test/",
        mcp_jwks_url="https://idp.test/keys",
        mcp_policy_file=policy,
        mcp_allowed_origins="https://client.test",
    )


def token(key, *, claims=None, headers=None):
    now = int(time.time())
    body = {
        "iss": "https://idp.test/",
        "aud": "https://ota.test/mcp",
        "sub": "operator",
        "client_id": "pilot",
        "iat": now - 1,
        "exp": now + 60,
        "scope": "ota:devices:read ota:devices:create ota:releases:read",
    }
    body.update(claims or {})
    return jwt.encode(
        body, key, algorithm="RS256", headers={"kid": "key-1", "typ": "at+jwt", **(headers or {})}
    )


def jwks(key):
    return {
        "keys": [
            {
                **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),
                "kid": "key-1",
                "alg": "RS256",
                "use": "sig",
            }
        ]
    }


async def mock_auth(settings, handler):
    auth = Auth(settings)
    await auth._client.aclose()
    auth._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return auth


def test_access_token_policy_intersection_and_cache(settings, signing_key):
    async def run():
        calls = []

        def handler(request):
            calls.append(request)
            assert str(request.url) == "https://idp.test/keys"
            return httpx.Response(200, json=jwks(signing_key))

        auth = await mock_auth(settings, handler)
        try:
            for _ in range(2):
                principal = await auth.authenticate("Bearer " + token(signing_key))
                assert principal.subject == "operator"
                assert principal.client_id == "pilot"
                assert principal.scopes == frozenset({"ota:devices:read"})
                assert principal.products == frozenset({"sen66"})
                assert principal.device_ids == frozenset({"device-1"})
            assert len(calls) == 1
        finally:
            await auth.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "claims,headers",
    [
        ({"aud": "https://other.test/mcp"}, {}),
        ({"iss": "https://idp.test"}, {}),
        ({"exp": 1}, {}),
        ({"nbf": time.time() + 3600}, {}),
        ({"iat": time.time() + 3600}, {}),
        ({"iat": "1"}, {}),
        ({"exp": True}, {}),
        ({"sub": ""}, {}),
        ({"client_id": 1}, {}),
        ({"exp": float("inf")}, {}),
        ({"exp": float("nan")}, {}),
        ({"client_id": "unknown"}, {}),
        ({"sub": "other"}, {}),
        ({"scope": ["ota:devices:read"]}, {}),
        ({}, {"typ": "JWT"}),
        ({}, {"kid": "unknown"}),
        ({}, {"crit": ["foo"]}),
    ],
)
def test_invalid_access_tokens(settings, signing_key, claims, headers):
    async def run():
        auth = await mock_auth(settings, lambda _: httpx.Response(200, json=jwks(signing_key)))
        try:
            with pytest.raises(APIError) as error:
                await auth.authenticate(
                    "Bearer " + token(signing_key, claims=claims, headers=headers)
                )
            assert error.value.status_code == 401
            assert "resource_metadata=" in error.value.headers["WWW-Authenticate"]
        finally:
            await auth.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "authorization",
    ["", "cookie", "Bearer", "Bearer x", "Basic abc", "Bearer  abc", "Bearer " + "x" * 17000],
)
def test_other_credentials_do_not_fetch_keys(settings, authorization):
    async def run():
        def handler(_):
            pytest.fail("Invalid credentials must not trigger network access")

        auth = await mock_auth(settings, handler)
        try:
            with pytest.raises(APIError):
                await auth.authenticate(authorization)
        finally:
            await auth.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://evil.test"}),
        httpx.Response(500),
        httpx.Response(200, content="bad json"),
        httpx.Response(200, json={"keys": []}),
        httpx.Response(200, json={"keys": [None]}),
        httpx.Response(200, content=b"x" * 262145),
    ],
)
def test_jwks_fail_closed_and_retry_bounded(settings, signing_key, response):
    async def run():
        calls = []

        def handler(_):
            calls.append(1)
            return response

        auth = await mock_auth(settings, handler)
        try:
            for _ in range(2):
                with pytest.raises(APIError) as error:
                    await auth.authenticate("Bearer " + token(signing_key))
                assert error.value.status_code == 401
            assert len(calls) == 1
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_key_rotation_and_stale_cache(settings, signing_key, monkeypatch):
    async def run():
        now = [1000.0]
        monkeypatch.setattr("app.mcp_server.auth.time.monotonic", lambda: now[0])
        replacement = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        responses = [jwks(signing_key), jwks(replacement)]
        auth = await mock_auth(settings, lambda _: httpx.Response(200, json=responses.pop(0)))
        try:
            await auth.authenticate("Bearer " + token(signing_key))
            now[0] += 301
            await auth.authenticate("Bearer " + token(replacement))
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + token(signing_key))
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_unknown_key_refresh_and_expired_cache_fail_closed(settings, signing_key, monkeypatch):
    async def run():
        now = [1000.0]
        monkeypatch.setattr("app.mcp_server.auth.time.monotonic", lambda: now[0])
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(200, json=jwks(signing_key))
            raise httpx.ConnectError("test network failure", request=request)

        auth = await mock_auth(settings, handler)
        try:
            await auth.authenticate("Bearer " + token(signing_key))
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + token(signing_key, headers={"kid": "new"}))
            assert len(calls) == 1
            now[0] += 301
            for _ in range(2):
                with pytest.raises(APIError):
                    await auth.authenticate("Bearer " + token(signing_key))
            assert len(calls) == 2
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_explicit_all_objects_and_signature_verification(settings, signing_key):
    settings.mcp_policy_file.write_text(
        json.dumps(
            {
                "clients": {
                    "pilot": {
                        "subjects": ["operator"],
                        "scopes": ["ota:devices:read"],
                        "products": "*",
                        "device_ids": "*",
                    }
                }
            }
        )
    )

    async def run():
        auth = await mock_auth(settings, lambda _: httpx.Response(200, json=jwks(signing_key)))
        try:
            principal = await auth.authenticate("Bearer " + token(signing_key))
            assert principal.products is None and principal.device_ids is None
            other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + token(other_key))
            access_token = token(signing_key)
            claims = jwt.decode(access_token, options={"verify_signature": False})
            for name in ("iss", "aud", "exp", "iat", "sub", "client_id"):
                reduced = {key: value for key, value in claims.items() if key != name}
                missing = jwt.encode(
                    reduced,
                    signing_key,
                    algorithm="RS256",
                    headers={"typ": "at+jwt", "kid": "key-1"},
                )
                with pytest.raises(APIError):
                    await auth.authenticate("Bearer " + missing)
            hs256 = jwt.encode(
                claims,
                "test-secret" * 8,
                algorithm="HS256",
                headers={"typ": "at+jwt", "kid": "key-1"},
            )
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + hs256)
            settings.mcp_mode = "off"
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + access_token)
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_discovery_host_origin_and_challenges(settings):
    async def run():
        auth = Auth(settings)
        try:
            assert auth.metadata()["resource"] == "https://ota.test/mcp"
            assert auth.metadata()["authorization_servers"] == ["https://idp.test/"]
            assert auth.check_origin("ota.test", None)
            assert auth.check_origin("ota.test", "https://client.test")
            assert not auth.check_origin("evil.test", None)
            for origin in ["null", "", "https://client.test/", "https://evil.test"]:
                assert not auth.check_origin("ota.test", origin)
            assert 'error="insufficient_scope"' in auth.challenge("ota:devices:read")
            assert "\\r" not in auth.challenge("evil\r\nheader")
        finally:
            await auth.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("mcp_mode", "write"),
        ("mcp_resource_url", "https://ota.test/mcp/"),
        ("mcp_resource_url", "http://ota.test/mcp"),
        ("mcp_resource_url", "https://ota.test/mcp?a"),
        ("mcp_issuer", "http://idp.test"),
        ("mcp_jwks_url", "https://user:pass@idp.test/keys"),
        ("mcp_jwks_url", "https://idp.test/keys#fragment"),
        ("mcp_allowed_origins", "*"),
        ("mcp_allowed_origins", "https://client.test/"),
        ("mcp_policy_file", None),
    ],
)
def test_invalid_configuration(settings, field, value):
    values = settings.model_dump()
    values[field] = value
    with pytest.raises(ValidationError):
        Settings(**values)


def test_default_off_and_invalid_policy(settings):
    assert Settings(public_base_url="https://ota.test").mcp_mode == "off"
    settings.mcp_policy_file.write_text('{"clients":{"pilot":{"subjects":["operator"]}}}')
    with pytest.raises(ValueError, match="policy"):
        Auth(settings)


def test_mcp_preflight_checks_keys_without_touching_data(
    settings, signing_key, monkeypatch, tmp_path
):
    from app.mcp_server import preflight

    settings.public_base_url = "https://devices.test"
    settings.data_dir = tmp_path / "unused"
    response = jwks(signing_key)

    async def run():
        auth = await mock_auth(settings, lambda _: httpx.Response(200, json=response))
        monkeypatch.setattr(preflight, "Auth", lambda _: auth)
        await preflight.check(settings)

    asyncio.run(run())
    response["keys"] = []
    with pytest.raises(ValueError):
        asyncio.run(run())
    assert not settings.data_dir.exists()


@pytest.mark.parametrize("mode", ["off", "read", "propose"])
def test_mcp_preflight_requires_enabled_separate_host(settings, mode):
    from app.mcp_server.preflight import check

    settings.mcp_mode = mode
    with pytest.raises(ValueError):
        asyncio.run(check(settings))


def test_preflight_sanitizes_invalid_policy(settings, monkeypatch, capsys):
    from app.mcp_server import preflight

    settings.public_base_url = "https://devices.test"
    settings.mcp_policy_file.write_text(
        '{"clients":{"secret-canary":{"subjects":["a"],"scopes":["ota:typo"],"device_ids":"*","products":"*"}}}'
    )
    monkeypatch.setattr(preflight, "Settings", lambda: settings)
    with pytest.raises(SystemExit, match="preflight failed") as error:
        preflight.run()
    output = capsys.readouterr()
    assert "secret-canary" not in str(error.value) + output.out + output.err


def bearer_config(settings, **fields):
    token = "mcp_" + secrets.token_hex(32)
    policy = json.loads(settings.mcp_policy_file.read_text())
    policy["clients"]["pilot"].update(bearer_sha256=hashlib.sha256(token.encode()).hexdigest())
    policy["clients"]["pilot"].update(fields)
    settings.mcp_policy_file.write_text(json.dumps(policy))
    return Settings(
        **(
            settings.model_dump()
            | {
                "mcp_auth_mode": "bearer",
                "mcp_issuer": "",
                "mcp_jwks_url": "",
                "public_base_url": "https://devices.test",
            }
        )
    ), token


def test_bearer_preflight_read_and_revocation(settings, signing_key, monkeypatch):
    from app.mcp_server import preflight

    async def unreachable(*args):
        pytest.fail("unexpected JWKS fetch")

    monkeypatch.setattr(Auth, "verification_keys", unreachable)
    cfg, secret = bearer_config(settings, bearer_expires_at="2099-01-01T00:00:00Z")

    async def run():
        await preflight.check(cfg)
        auth = Auth(cfg)
        try:
            principal = await auth.authenticate("bEaReR " + secret)
            assert principal.client_id == "pilot" and principal.subject == "operator"
            assert principal.products == {"sen66"} and principal.device_ids == {"device-1"}
            assert principal.scopes == {"ota:devices:read"}
            assert principal.expires_at.year == 2099
            for value in (
                "",
                "Basic " + secret,
                "Bearer  " + secret,
                "Bearer " + token(signing_key),
                "Bearer " + secret + " ",
                "Bearer mcp_" + "0" * 64,
            ):
                with pytest.raises(APIError):
                    await auth.authenticate(value)
            cfg.mcp_policy_file.write_text('{"clients":{}}')
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + secret)
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_bearer_expired(settings):
    from app.mcp_server import preflight

    cfg, secret = bearer_config(settings, bearer_expires_at="2020-01-01T00:00:00Z")
    with pytest.raises(ValueError):
        asyncio.run(preflight.check(cfg))

    async def run():
        auth = Auth(cfg)
        try:
            with pytest.raises(APIError):
                await auth.authenticate("Bearer " + secret)
        finally:
            await auth.aclose()

    asyncio.run(run())


def test_bearer_exclusive_and_unambiguous(settings):
    with pytest.raises(ValidationError):
        Settings(**(settings.model_dump() | {"mcp_auth_mode": "bearer"}))
    cfg, _ = bearer_config(settings)
    with pytest.raises(ValueError):
        Auth(settings)
    policy = json.loads(cfg.mcp_policy_file.read_text())
    policy["clients"]["second"] = policy["clients"]["pilot"]
    cfg.mcp_policy_file.write_text(json.dumps(policy))
    with pytest.raises(ValueError):
        Auth(cfg)


@pytest.mark.parametrize(
    "fields",
    [
        {"bearer_sha256": None},
        {"bearer_sha256": "plaintext"},
        {"subjects": ["alice", "bob"]},
        {"bearer_expires_at": "2099-01-01T00:00:00"},
    ],
)
def test_bearer_invalid_policy(settings, fields):
    cfg, _ = bearer_config(settings, **fields)
    with pytest.raises(ValueError):
        Auth(cfg)
