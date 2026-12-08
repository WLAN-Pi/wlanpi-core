"""Application settings loaded from the environment."""

import logging
import os
import socket
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from wlanpi_core import constants
from wlanpi_core.api.openapi_docs import OPENAPI_DESCRIPTION, OPENAPI_TAGS

log = logging.getLogger(__name__)

VALID_WLAN_MANAGEMENT = ("auto", "manual")
DEFAULT_ACCESS_TOKEN_EXPIRE_DAYS = 7
MAX_ACCESS_TOKEN_EXPIRE_DAYS = 365
# Optional KEY=value overrides; environment variables take precedence.
CONFIG_ENV_FILE = "/etc/wlanpi-core/config.env"
ETH0_ADDRESS = Path("/sys/class/net/eth0/address")
CORE_API_PORT = 31415
MCP_PORT = 8767
_warned_unreadable_config_env = False


def expected_hostname() -> str | None:
    """Return wlanpi-<last 3 hex digits of the eth0 MAC>, or None without eth0.

    Same rule as expected_hostname in wlanpi-generate-certs.sh, which matches
    the name wlanpi-rename-at-startup assigns. That script honors the
    WLANPI_ETH0_MAC test hook, so this reads it too.
    """
    mac = os.environ.get("WLANPI_ETH0_MAC") or None
    if mac is None:
        try:
            mac = ETH0_ADDRESS.read_text()
        except OSError:
            return None
    mac = mac.strip().replace(":", "").lower()
    if len(mac) < 3:
        return None
    return f"wlanpi-{mac[-3:]}"


def oauth_host() -> str:
    """Return the .local name OAuth URLs are built on."""
    host = (expected_hostname() or socket.gethostname()).lower()
    return host if host.endswith(".local") else f"{host}.local"


def _url_host(url: str) -> str | None:
    """Return the host of url as it appears in a URL (IPv6 in brackets), or None."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    return f"[{host}]" if ":" in host else host


class Settings(BaseSettings):
    """Application configuration settings."""

    API_DEFAULT_TIMEOUT: int = 20

    ACCESS_TOKEN_EXPIRE_DAYS: int = DEFAULT_ACCESS_TOKEN_EXPIRE_DAYS

    API_V1_STR: str = constants.API_V1_STR

    PROJECT_NAME: str = constants.PROJECT_NAME

    PROJECT_DESCRIPTION: str = OPENAPI_DESCRIPTION

    TAGS_METADATA: list[Any] = OPENAPI_TAGS

    base_dir: Path = Path(__file__).parent.parent.absolute()

    # "auto": Core manages Wi-Fi interfaces; "manual": Core leaves Wi-Fi to the operator.
    WLAN_MANAGEMENT: str = "auto"

    @field_validator("WLAN_MANAGEMENT", mode="before")
    @classmethod
    def _normalize_wlan_management(cls, value: Any) -> str:
        """Accept only auto/manual; fall back to auto so startup never fails."""
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in VALID_WLAN_MANAGEMENT:
                return normalized
        log.warning("Invalid WLAN_MANAGEMENT=%r; falling back to 'auto'", value)
        return "auto"

    @field_validator("ACCESS_TOKEN_EXPIRE_DAYS", mode="before")
    @classmethod
    def _bound_access_token_expire_days(cls, value: Any) -> int:
        """Fall back to the default so a bad value never stops startup."""
        try:
            days = int(value) if isinstance(value, (int, str)) else 0
        except ValueError:
            days = 0
        if 1 <= days <= MAX_ACCESS_TOKEN_EXPIRE_DAYS:
            return days
        log.warning(
            "Invalid ACCESS_TOKEN_EXPIRE_DAYS=%r; falling back to %d",
            value,
            DEFAULT_ACCESS_TOKEN_EXPIRE_DAYS,
        )
        return DEFAULT_ACCESS_TOKEN_EXPIRE_DAYS

    # OAuth issuer and resource URLs; empty means derive from the hostname.
    OAUTH_ISSUER: str = ""
    OAUTH_CORE_AUDIENCE: str = ""
    OAUTH_MCP_RESOURCE: str = ""
    # Master switch for the OAuth authorization server. When false, metadata,
    # /oauth/register, /oauth/token, /oauth/revoke and the internal authorize
    # and grants endpoints answer 404.
    OAUTH_ENABLED: bool = True
    # Dynamic client registration (RFC 7591) at /oauth/register.
    OAUTH_DCR_ENABLED: bool = True
    # https origins (scheme://host[:port]) DCR accepts as redirect URIs.
    OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST: list[str] = []

    @model_validator(mode="after")
    def _derive_oauth_urls(self) -> Self:
        """Fill unset OAuth URLs from OAUTH_ISSUER's host, or the .local hostname.

        The audiences follow a configured issuer, so setting OAUTH_ISSUER
        alone moves all three URLs to the same host.
        """
        if not (
            self.OAUTH_ISSUER and self.OAUTH_CORE_AUDIENCE and self.OAUTH_MCP_RESOURCE
        ):
            host = _url_host(self.OAUTH_ISSUER) or oauth_host()
            self.OAUTH_ISSUER = self.OAUTH_ISSUER or f"https://{host}"
            self.OAUTH_CORE_AUDIENCE = (
                self.OAUTH_CORE_AUDIENCE or f"https://{host}:{CORE_API_PORT}"
            )
            self.OAUTH_MCP_RESOURCE = (
                self.OAUTH_MCP_RESOURCE or f"https://{host}:{MCP_PORT}/mcp"
            )
        return self

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=CONFIG_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )


def load_settings() -> Settings:
    """Return the settings, tolerating an unreadable config.env.

    pydantic-settings raises PermissionError when /etc/wlanpi-core/config.env
    exists but the process cannot read it. Warn once and fall back to
    environment variables and defaults.
    """
    global _warned_unreadable_config_env
    try:
        return Settings()
    except PermissionError:
        if not _warned_unreadable_config_env:
            _warned_unreadable_config_env = True
            log.warning(
                "Cannot read %s (permission denied); continuing with "
                "environment variables and defaults",
                CONFIG_ENV_FILE,
            )
        return Settings(_env_file=None)


settings = load_settings()


def wlan_management_is_manual() -> bool:
    """Return True when wlanpi-core is configured to leave Wi-Fi alone."""
    return settings.WLAN_MANAGEMENT == "manual"
