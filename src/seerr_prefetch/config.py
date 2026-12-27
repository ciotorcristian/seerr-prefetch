"""Environment variable loading and validation for seerr-prefetch."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_jellyfin_id(value: str) -> str:
    """Normalize a Jellyfin user/item UUID by stripping hyphens and lowercasing."""
    return value.strip().replace("-", "").lower()


def _parse_csv(raw: str | list[str] | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else raw.split(",")
    return tuple(item.strip() for item in items if item and item.strip())


def _normalize_url(value: str, field_name: str) -> str:
    cleaned = value.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    return cleaned


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Required connection settings
    jellyfin_url: str = Field(..., alias="JELLYFIN_URL")
    jellyfin_api_key: SecretStr = Field(..., alias="JELLYFIN_API_KEY")
    seerr_url: str = Field(..., alias="SEERR_URL")
    seerr_api_key: SecretStr = Field(..., alias="SEERR_API_KEY")

    # Polling & playback trigger rules
    poll_interval: int = Field(default=60, ge=1, alias="POLL_INTERVAL")
    remaining_episodes: int = Field(default=2, ge=0, alias="REMAINING_EPISODES")
    min_watch_percent: float = Field(default=10.0, ge=0.0, le=100.0, alias="MIN_WATCH_PERCENT")

    # Next-season guardrails
    allow_unaired_seasons: bool = Field(default=False, alias="ALLOW_UNAIRED_SEASONS")
    unaired_lookahead_days: int = Field(default=0, ge=0, alias="UNAIRED_LOOKAHEAD_DAYS")
    retry_declined: bool = Field(default=False, alias="RETRY_DECLINED")

    # User filtering & attribution
    included_users: str = Field(default="", alias="INCLUDED_USERS")
    excluded_users: str = Field(default="", alias="EXCLUDED_USERS")
    user_cache_ttl: int = Field(default=3600, ge=1, alias="USER_CACHE_TTL")
    user_cache_refresh_cooldown: int = Field(default=60, ge=0, alias="USER_CACHE_REFRESH_COOLDOWN")
    fallback_seerr_user_id: int | None = Field(default=None, ge=1, alias="FALLBACK_SEERR_USER_ID")
    require_linked_user: bool = Field(default=True, alias="REQUIRE_LINKED_USER")

    # Seerr request options & overrides
    request_4k: bool = Field(default=False, alias="REQUEST_4K")
    seerr_server_id: int | None = Field(default=None, ge=0, alias="SEERR_SERVER_ID")
    seerr_profile_id: int | None = Field(default=None, ge=0, alias="SEERR_PROFILE_ID")
    seerr_root_folder: str | None = Field(default=None, alias="SEERR_ROOT_FOLDER")

    # Caching, resilience, observability
    cache_ttl_seconds: int = Field(default=21600, ge=0, alias="CACHE_TTL_SECONDS")
    dry_run: bool = Field(default=False, alias="DRY_RUN")
    http_connect_timeout: float = Field(default=5.0, gt=0.0, alias="HTTP_CONNECT_TIMEOUT")
    http_read_timeout: float = Field(default=15.0, gt=0.0, alias="HTTP_READ_TIMEOUT")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", alias="LOG_LEVEL"
    )
    webhook_url: SecretStr | None = Field(default=None, alias="WEBHOOK_URL")
    heartbeat_file: str = Field(default="/tmp/seerr-prefetch-heartbeat", alias="HEARTBEAT_FILE")

    @field_validator("jellyfin_url")
    @classmethod
    def _validate_jellyfin_url(cls, value: str) -> str:
        return _normalize_url(value, "JELLYFIN_URL")

    @field_validator("seerr_url")
    @classmethod
    def _validate_seerr_url(cls, value: str) -> str:
        return _normalize_url(value, "SEERR_URL")

    @field_validator("jellyfin_api_key", "seerr_api_key")
    @classmethod
    def _validate_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("API key must not be empty")
        return SecretStr(value.get_secret_value().strip())

    @field_validator("fallback_seerr_user_id", "seerr_server_id", "seerr_profile_id", mode="before")
    @classmethod
    def _empty_str_to_none_int(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("seerr_root_folder", mode="before")
    @classmethod
    def _empty_str_to_none_str(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        return value

    @field_validator("webhook_url", mode="before")
    @classmethod
    def _validate_webhook_url(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            raw = value.get_secret_value().strip()
        elif isinstance(value, str):
            raw = value.strip()
        else:
            return value
        if not raw:
            return None
        return SecretStr(_normalize_url(raw, "WEBHOOK_URL"))

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized == "WARN":
                return "WARNING"
            return normalized
        return value

    @property
    def included_user_tokens(self) -> frozenset[str]:
        """Normalized lowercase usernames and dash-stripped user IDs to include."""
        return _build_user_token_set(self.included_users)

    @property
    def excluded_user_tokens(self) -> frozenset[str]:
        """Normalized lowercase usernames and dash-stripped user IDs to exclude."""
        return _build_user_token_set(self.excluded_users)

    def secrets_to_redact(self) -> tuple[str, ...]:
        """Return non-empty secret strings that must never appear in logs."""
        secrets = [
            self.jellyfin_api_key.get_secret_value(),
            self.seerr_api_key.get_secret_value(),
        ]
        if self.webhook_url is not None:
            webhook_val = self.webhook_url.get_secret_value()
            if webhook_val:
                secrets.append(webhook_val)
        return tuple(s for s in secrets if s)


def _is_hex_uuid(value: str) -> bool:
    stripped = value.replace("-", "")
    return len(stripped) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in stripped)


def _build_user_token_set(csv_value: str) -> frozenset[str]:
    tokens: set[str] = set()
    for entry in _parse_csv(csv_value):
        lower = entry.lower()
        tokens.add(lower)
        if _is_hex_uuid(entry):
            tokens.add(normalize_jellyfin_id(entry))
    return frozenset(tokens)
