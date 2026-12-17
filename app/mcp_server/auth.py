"""Exclusive OAuth or static bearer authentication with local policy."""

import asyncio
import hashlib
import hmac
import json
import math
import re
import ssl
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.config import Settings
from app.errors import APIError
from app.mcp_server.context import PROPOSE_SCOPES, READ_SCOPES, Principal

JWKS_MAX_BYTES = 262144
JWKS_TTL = 300
JWKS_REFRESH_INTERVAL = 30
TOKEN_MAX_BYTES = 16384


class ClientPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bearer_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)
    bearer_expires_at: AwareDatetime | None = None
    subjects: list[str]
    scopes: list[str]
    products: list[str] | str
    device_ids: list[str] | str

    @field_validator("subjects", "scopes")
    @classmethod
    def identifiers(cls, value: list[str]) -> list[str]:
        if not value or any(not item or any(c.isspace() for c in item) for item in value):
            raise ValueError("Policy identifiers must be nonempty strings without whitespace")
        return value

    @field_validator("products", "device_ids")
    @classmethod
    def restrictions(cls, value: list[str] | str) -> list[str] | str:
        if isinstance(value, str):
            if value != "*":
                raise ValueError("Only '*' permits all objects")
        elif any(not item or item == "*" for item in value):
            raise ValueError("Object restrictions must be explicit identifiers")
        return value


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    clients: dict[str, ClientPolicy]


def _read_policy(path: Path | None, mode: str) -> Policy:
    if path is None:
        raise ValueError("MCP policy file is required")
    try:
        with path.open("rb") as source:
            contents = source.read(1048577)
        if len(contents) > 1048576:
            raise ValueError("MCP policy file exceeds size limit")
        policy = Policy.model_validate_json(contents)
    except (OSError, ValidationError):
        raise ValueError("MCP policy file is missing or invalid") from None
    seen: set[str] = set()
    for name, client in policy.clients.items():
        digest = client.bearer_sha256
        if mode == "bearer":
            if not name.strip() or not digest or digest in seen or len(client.subjects) != 1:
                raise ValueError("Each bearer client needs one subject and a unique token hash")
            seen.add(digest)
        elif digest is not None or client.bearer_expires_at is not None:
            raise ValueError("Bearer credentials require bearer mode")
    return policy


class Auth:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.policy = _read_policy(settings.mcp_policy_file, settings.mcp_auth_mode)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl.create_default_context(),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )
        self._keys: dict[str, jwt.PyJWK] = {}
        self._expires = 0.0
        self._last_attempt = float("-inf")
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def scopes(self) -> frozenset[str]:
        return PROPOSE_SCOPES if self.settings.mcp_mode == "propose" else READ_SCOPES

    def policy_identity(
        self,
        subject: str,
        client_id: str,
        scopes: frozenset[str],
        expires_at: datetime | None = None,
        *,
        refresh: bool = False,
    ) -> Principal | None:
        source = (
            _read_policy(self.settings.mcp_policy_file, self.settings.mcp_auth_mode)
            if refresh
            else self.policy
        )
        return self._identity(source, subject, client_id, scopes, expires_at)

    def _identity(
        self,
        source: Policy,
        subject: str,
        client_id: str,
        scopes: frozenset[str],
        expires_at: datetime | None,
    ) -> Principal | None:
        policy = source.clients.get(client_id)
        if policy is None or subject not in policy.subjects:
            return None
        issuer = self.settings.mcp_issuer or ""
        if self.settings.mcp_auth_mode == "bearer":
            expires_at = policy.bearer_expires_at
            if expires_at is not None and expires_at <= datetime.now(UTC):
                return None
            # Bind pending approvals to this credential and resource, even after rotation.
            binding = f"{self.settings.mcp_resource_url}:{policy.bearer_sha256}"
            issuer = "local:" + hashlib.sha256(binding.encode()).hexdigest()
        return Principal(
            subject=subject,
            client_id=client_id,
            issuer=issuer,
            scopes=scopes.intersection(policy.scopes, self.scopes),
            products=None if policy.products == "*" else frozenset(policy.products),
            device_ids=None if policy.device_ids == "*" else frozenset(policy.device_ids),
            expires_at=expires_at,
        )

    def metadata(self) -> dict[str, Any]:
        return {
            "resource": self.settings.mcp_resource_url,
            "authorization_servers": [self.settings.mcp_issuer],
            "scopes_supported": sorted(self.scopes),
            "bearer_methods_supported": ["header"],
        }

    def challenge(self, scope: str | None = None) -> str:
        if self.settings.mcp_auth_mode == "bearer":
            result = 'Bearer realm="mcp"'
        else:
            resource = urlsplit(self.settings.mcp_resource_url or "")
            metadata = (
                f"{resource.scheme}://{resource.netloc}/.well-known/oauth-protected-resource/mcp"
            )
            result = f'Bearer resource_metadata="{metadata}"'
        if scope is not None:
            # Only known server scopes can be placed in a response header.
            scopes = sorted(set(scope.split()) & self.scopes)
            result += ', error="insufficient_scope"'
            if scopes:
                result += f', scope="{" ".join(scopes)}"'
        return result

    def check_origin(self, host: str, origin: str | None) -> bool:
        resource = urlsplit(self.settings.mcp_resource_url or "")
        if host.lower() != resource.netloc.lower():
            return False
        return origin is None or (
            bool(origin) and origin in self.settings.mcp_allowed_origins.split(",")
        )

    def _unauthorized(self) -> APIError:
        return APIError(401, "invalid_token", headers={"WWW-Authenticate": self.challenge()})

    async def verification_keys(self, kid: str | None = None) -> dict[str, jwt.PyJWK]:
        """Resolve trusted keys, allowing a cold preflight without a user token."""
        async with asyncio.timeout(6):
            async with self._lock:
                now = time.monotonic()
                if now < self._expires and (kid is None or kid in self._keys):
                    return self._keys
                if now - self._last_attempt < JWKS_REFRESH_INTERVAL:
                    raise self._unauthorized()
                self._last_attempt = now
                if self.settings.mcp_jwks_url is None:
                    raise self._unauthorized()
                async with self._client.stream("GET", self.settings.mcp_jwks_url) as response:
                    response.raise_for_status()
                    payload = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=16384):
                        payload.extend(chunk)
                        if len(payload) > JWKS_MAX_BYTES:
                            raise ValueError("JWKS exceeds size limit")
                document = json.loads(payload)
                if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
                    raise TypeError("Invalid JWKS")
                entries = document["keys"]
                if len(entries) > 32:
                    raise ValueError("Too many JWKS keys")
                keys: dict[str, jwt.PyJWK] = {}
                for entry in entries:
                    if not isinstance(entry, dict):
                        raise TypeError("Invalid JWKS key")
                    if entry.get("kty") != "RSA" or entry.get("use", "sig") != "sig":
                        continue
                    if entry.get("alg", "RS256") != "RS256":
                        continue
                    if entry.get("key_ops", ["verify"]) != ["verify"] or "d" in entry:
                        continue
                    key_id = entry.get("kid")
                    if not isinstance(key_id, str) or not key_id or key_id in keys:
                        raise ValueError("Invalid or duplicated JWKS key id")
                    key = jwt.PyJWK.from_dict(entry, algorithm="RS256")
                    if key.key.key_size < 2048:
                        raise ValueError("RSA key too small")
                    keys[key_id] = key
                if not keys:
                    raise ValueError("No compatible verification keys")
                self._keys = keys
                self._expires = time.monotonic() + JWKS_TTL
                if kid is not None and kid not in keys:
                    raise self._unauthorized()
                return keys

    def _bearer(self, digest: str) -> Principal:
        # Read once for both verification and grants, including revocations in read mode.
        source = _read_policy(self.settings.mcp_policy_file, "bearer")
        for client_id, policy in source.clients.items():
            if hmac.compare_digest(digest, policy.bearer_sha256 or ""):
                identity = self._identity(source, policy.subjects[0], client_id, self.scopes, None)
                if identity is not None:
                    return identity
        raise self._unauthorized()

    async def authenticate(self, authorization: str) -> Principal:
        try:
            if self.settings.mcp_mode == "off" or len(authorization) > TOKEN_MAX_BYTES:
                raise self._unauthorized()
            parts = authorization.split(" ")
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
                raise self._unauthorized()
            token = parts[1]
            if self.settings.mcp_auth_mode == "bearer":
                if not re.fullmatch(r"mcp_[0-9a-f]{64}", token):
                    raise self._unauthorized()
                digest = hashlib.sha256(token.encode("ascii")).hexdigest()
                return await asyncio.to_thread(self._bearer, digest)
            header = jwt.get_unverified_header(token)
            if (
                header.get("alg") != "RS256"
                or header.get("typ") != "at+jwt"
                or not isinstance(header.get("kid"), str)
                or not header["kid"]
                or len(header["kid"]) > 256
                or "crit" in header
            ):
                raise self._unauthorized()
            key = (await self.verification_keys(header["kid"]))[header["kid"]]
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.settings.mcp_issuer,
                audience=self.settings.mcp_resource_url,
                options={"require": ["iss", "aud", "exp", "iat", "sub", "client_id"]},
            )
            subject, client_id = claims["sub"], claims["client_id"]
            if (
                not isinstance(subject, str)
                or not subject
                or not isinstance(client_id, str)
                or not client_id
            ):
                raise self._unauthorized()
            for name in ("exp", "iat", "nbf"):
                if name in claims and (
                    type(claims[name]) not in (int, float) or not math.isfinite(claims[name])
                ):
                    raise self._unauthorized()
            if claims["exp"] <= claims["iat"]:
                raise self._unauthorized()
            scope = claims.get("scope", "")
            if not isinstance(scope, str):
                raise self._unauthorized()
            identity = await asyncio.to_thread(
                self.policy_identity,
                subject,
                client_id,
                frozenset(scope.split()),
                datetime.fromtimestamp(claims["exp"], UTC),
                refresh=self.settings.mcp_mode == "propose",
            )
            if identity is None:
                raise self._unauthorized()
            return identity
        except APIError:
            raise
        except (
            jwt.PyJWTError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            OverflowError,
            OSError,
            httpx.HTTPError,
            TimeoutError,
        ) as exc:
            raise self._unauthorized() from exc
