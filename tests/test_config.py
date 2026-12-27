"""Unit tests for configuration loading and validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from seerr_prefetch.config import Settings, normalize_jellyfin_id


def _base_env() -> dict[str, str]:
    return {
        "JELLYFIN_URL": "http://jellyfin:8096/",
        "JELLYFIN_API_KEY": "jf-secret-key",
        "SEERR_URL": "http://seerr:5055/",
        "SEERR_API_KEY": "seerr-secret-key",
    }


def test_defaults_and_url_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.jellyfin_url == "http://jellyfin:8096"
    assert settings.seerr_url == "http://seerr:5055"
    assert settings.poll_interval == 60
    assert settings.remaining_episodes == 2
    assert settings.min_watch_percent == 10.0
    assert settings.allow_unaired_seasons is False
    assert settings.unaired_lookahead_days == 0
    assert settings.retry_declined is False
    assert settings.user_cache_ttl == 3600
    assert settings.require_linked_user is True
    assert settings.fallback_seerr_user_id is None
    assert settings.request_4k is False
    assert settings.seerr_server_id is None
    assert settings.seerr_profile_id is None
    assert settings.seerr_root_folder is None
    assert settings.cache_ttl_seconds == 21600
    assert settings.dry_run is False
    assert settings.log_level == "INFO"
    assert settings.webhook_url is None


def test_blank_optional_env_vars_become_none(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("FALLBACK_SEERR_USER_ID", "")
    monkeypatch.setenv("SEERR_SERVER_ID", "   ")
    monkeypatch.setenv("SEERR_PROFILE_ID", "")
    monkeypatch.setenv("SEERR_ROOT_FOLDER", "  ")
    monkeypatch.setenv("WEBHOOK_URL", "")
    monkeypatch.setenv("LOG_LEVEL", "warn")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.fallback_seerr_user_id is None
    assert settings.seerr_server_id is None
    assert settings.seerr_profile_id is None
    assert settings.seerr_root_folder is None
    assert settings.webhook_url is None
    assert settings.log_level == "WARNING"


def test_server_id_zero_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SEERR_SERVER_ID", "0")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.seerr_server_id == 0


def test_invalid_url_or_empty_api_key_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("JELLYFIN_URL", "not-a-url")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]

    monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
    monkeypatch.setenv("SEERR_API_KEY", "   ")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_user_filter_tokens_handle_case_and_uuid_dashes(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(
        "INCLUDED_USERS",
        "Alice, john-doe, 08BA1929-681E-4B24-929B-9245852F65C0",
    )

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    tokens = settings.included_user_tokens
    assert "alice" in tokens
    assert "john-doe" in tokens
    # Non-UUID hyphenated username should NOT strip dashes to avoid colliding with 'johndoe'.
    assert "johndoe" not in tokens
    assert "08ba1929-681e-4b24-929b-9245852f65c0" in tokens
    assert normalize_jellyfin_id("08BA1929-681E-4B24-929B-9245852F65C0") in tokens


def test_secrets_are_not_exposed_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("WEBHOOK_URL", "https://hooks.example.com/secret-token-123")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    rendered = repr(settings)
    assert "jf-secret-key" not in rendered
    assert "seerr-secret-key" not in rendered
    assert "secret-token-123" not in rendered
    assert set(settings.secrets_to_redact()) == {
        "jf-secret-key",
        "seerr-secret-key",
        "https://hooks.example.com/secret-token-123",
    }
