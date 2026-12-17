"""Validated runtime settings. Loading settings never creates directories."""

from ipaddress import ip_network
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    public_base_url: str
    data_dir: Path = Path("/data")
    display_timezone: str = "Europe/Prague"
    max_firmware_bytes: int = Field(default=8388608, gt=0)
    checkin_retention_days: int = Field(default=90, gt=0)
    offer_ttl_seconds: int = Field(default=600, gt=0)
    attempt_idle_timeout_seconds: int = Field(default=1800, gt=0)
    retry_backoff_seconds: int = Field(default=21600, gt=0)
    max_attempts_per_generation: int = Field(default=3, gt=0)
    max_concurrent_downloads: int = Field(default=4, gt=0)
    max_concurrent_uploads: int = Field(default=1, gt=0)
    trusted_proxy_ips: str = ""
    request_rate_limit: int = Field(default=600, gt=0)
    checkin_rate_limit: int = Field(default=120, gt=0)
    request_rate_window_seconds: int = Field(default=60, gt=0)
    max_rate_limit_clients: int = Field(default=10000, gt=0)
    admin_session_ttl_seconds: int = Field(default=28800, gt=0)
    admin_login_limit: int = Field(default=5, gt=0)
    admin_login_window_seconds: int = Field(default=300, gt=0)
    mcp_mode: Literal["off", "read", "propose"] = "off"
    mcp_auth_mode: Literal["oauth", "bearer"] = "oauth"
    mcp_resource_url: str | None = None
    mcp_issuer: str | None = None
    mcp_jwks_url: str | None = None
    mcp_allowed_origins: str = ""
    mcp_policy_file: Path | None = None
    mcp_inbox_dir: Path | None = None

    @field_validator("mcp_issuer", "mcp_jwks_url", mode="before")
    @classmethod
    def empty_oauth_setting(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("mcp_resource_url", "mcp_issuer", "mcp_jwks_url")
    @classmethod
    def mcp_https_url(cls, value: str | None) -> str | None:
        if value is not None:
            cls.https_url(value)
            if any(c in value for c in '"<>'):
                raise ValueError("MCP URLs contain invalid characters")
        return value

    @field_validator("mcp_allowed_origins")
    @classmethod
    def mcp_origins(cls, value: str) -> str:
        if value:
            for origin in value.split(","):
                cls.mcp_https_url(origin)
                if urlsplit(origin).path:
                    raise ValueError("MCP_ALLOWED_ORIGINS must contain exact HTTPS origins")
        return value

    @model_validator(mode="after")
    def mcp_configuration(self) -> "Settings":
        if self.mcp_resource_url and urlsplit(self.mcp_resource_url).path != "/mcp":
            raise ValueError("MCP_RESOURCE_URL must use the exact /mcp path")
        if self.mcp_mode != "off":
            if not self.mcp_resource_url or not self.mcp_policy_file:
                raise ValueError("Enabled MCP requires resource and policy settings")
            if self.mcp_auth_mode == "oauth":
                if not self.mcp_issuer or not self.mcp_jwks_url:
                    raise ValueError("MCP OAuth requires issuer and JWKS")
            elif self.mcp_issuer or self.mcp_jwks_url:
                raise ValueError("Unset issuer and JWKS for static bearer authentication")
        return self

    @field_validator("public_base_url")
    @classmethod
    def https_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
            raise ValueError("PUBLIC_BASE_URL contains invalid characters")
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "?" in value
            or "#" in value
            or any(c.isspace() for c in value)
        ):
            raise ValueError(
                "PUBLIC_BASE_URL must be an absolute HTTPS URL without credentials or query"
            )
        _ = parts.port
        return value.rstrip("/")

    @field_validator("display_timezone")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:
            raise ValueError("DISPLAY_TIMEZONE must name an IANA timezone") from exc
        return value

    @field_validator("trusted_proxy_ips")
    @classmethod
    def explicit_proxy_networks(cls, value: str) -> str:
        if value:
            for entry in value.split(","):
                network = ip_network(entry.strip(), strict=False)
                if network.prefixlen == 0:
                    raise ValueError("Proxy trust must use explicit addresses or limited networks")
        return value

    @property
    def firmware_dir(self) -> Path:
        return self.data_dir / "firmware"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"


def firmware_url(settings: Settings, release_id: object) -> str:
    return f"{settings.public_base_url}/api/v1/releases/{release_id}/firmware"
