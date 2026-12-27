"""Jellyfin API client for polling active TV sessions and resolving series metadata."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from seerr_prefetch.config import normalize_jellyfin_id

logger = logging.getLogger(__name__)

_EMPTY_GUID = "0" * 32


class JellyfinError(Exception):
    """Raised when a Jellyfin API call fails or returns an invalid response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class JellyfinSystemInfo:
    """Minimal server metadata returned by GET /System/Info."""

    server_name: str
    version: str


@dataclass(frozen=True)
class PlaybackSession:
    """Active TV episode playback session extracted from GET /Sessions."""

    session_id: str | None
    user_id: str
    user_name: str
    series_id: str
    series_name: str
    season_number: int
    episode_number: int
    episode_number_end: int | None = None
    runtime_ticks: int | None = None
    position_ticks: int | None = None
    is_paused: bool = False

    @property
    def effective_episode_number(self) -> int:
        """Return max(IndexNumber, IndexNumberEnd) for multi-episode files."""
        if self.episode_number_end is not None:
            return max(self.episode_number, self.episode_number_end)
        return self.episode_number

    @property
    def watch_percent(self) -> float | None:
        """Return playback completion percentage (0-100), or None if ticks unavailable."""
        if (
            self.runtime_ticks is None
            or self.runtime_ticks <= 0
            or self.position_ticks is None
            or self.position_ticks < 0
        ):
            return None
        percent = (self.position_ticks / self.runtime_ticks) * 100.0
        return min(percent, 100.0)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


class JellyfinClient:
    """HTTP client for Jellyfin's REST API using MediaBrowser Token auth."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        series_cache_ttl: int = 3600,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._series_cache_ttl = series_cache_ttl
        self._clock = clock
        self._series_tmdb_cache: dict[str, tuple[int, float]] = {}

        headers = {
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
            pool=connect_timeout,
        )

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                base_url=self._base_url,
                headers=headers,
                timeout=timeout,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> JellyfinClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request_json(self, method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            response = self._client.request(method, path, params=params)
        except httpx.TimeoutException as exc:
            raise JellyfinError(f"Jellyfin request to {path} timed out") from exc
        except httpx.RequestError as exc:
            raise JellyfinError(
                f"Jellyfin connection error on {path}: {exc.__class__.__name__}"
            ) from exc

        if response.status_code == 401:
            raise JellyfinError(
                f"Jellyfin authentication failed on {path} (HTTP 401 — check JELLYFIN_API_KEY)",
                status_code=401,
            )
        if response.status_code == 403:
            raise JellyfinError(
                f"Jellyfin access forbidden on {path} (HTTP 403)",
                status_code=403,
            )
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            hint = f" (Retry-After: {retry_after})" if retry_after else ""
            raise JellyfinError(
                f"Jellyfin rate limited request to {path} (HTTP 429){hint}",
                status_code=429,
            )
        if response.status_code >= 400:
            raise JellyfinError(
                f"Jellyfin returned HTTP {response.status_code} on {path}",
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise JellyfinError(
                f"Jellyfin returned non-JSON response on {path} (check JELLYFIN_URL)"
            ) from exc

    def check_connection(self) -> JellyfinSystemInfo:
        """Verify connectivity and API key validity via GET /System/Info."""
        data = self._request_json("GET", "/System/Info")
        if not isinstance(data, dict):
            raise JellyfinError("Unexpected response format from Jellyfin /System/Info")
        return JellyfinSystemInfo(
            server_name=str(data.get("ServerName") or "Jellyfin"),
            version=str(data.get("Version") or "unknown"),
        )

    def get_active_episode_sessions(self) -> list[PlaybackSession]:
        """Poll GET /Sessions and extract active TV Episode playback sessions."""
        raw_sessions = self._request_json("GET", "/Sessions")
        if not isinstance(raw_sessions, list):
            raise JellyfinError(
                "Unexpected response format from Jellyfin /Sessions (expected list)"
            )

        sessions: list[PlaybackSession] = []
        for entry in raw_sessions:
            if not isinstance(entry, dict):
                continue

            now_playing = entry.get("NowPlayingItem")
            if not isinstance(now_playing, dict):
                continue

            item_type = now_playing.get("Type")
            if item_type != "Episode":
                continue

            user_id = entry.get("UserId")
            if not isinstance(user_id, str) or not user_id.strip():
                logger.debug("Skipping Jellyfin episode session with missing UserId")
                continue
            if normalize_jellyfin_id(user_id) == _EMPTY_GUID:
                logger.debug("Skipping Jellyfin episode session with empty GUID UserId")
                continue

            series_id = now_playing.get("SeriesId")
            if not isinstance(series_id, str) or not series_id.strip():
                logger.debug("Skipping Jellyfin episode session with missing SeriesId")
                continue

            season_number = _as_int(now_playing.get("ParentIndexNumber"))
            episode_number = _as_int(now_playing.get("IndexNumber"))
            if season_number is None or episode_number is None:
                logger.debug(
                    "Skipping Jellyfin episode session for '%s' missing ParentIndexNumber/IndexNumber",
                    now_playing.get("SeriesName") or now_playing.get("Name") or series_id,
                )
                continue

            play_state = entry.get("PlayState")
            position_ticks: int | None = None
            is_paused = False
            if isinstance(play_state, dict):
                position_ticks = _as_int(play_state.get("PositionTicks"))
                is_paused = bool(play_state.get("IsPaused", False))

            sessions.append(
                PlaybackSession(
                    session_id=entry.get("Id") if isinstance(entry.get("Id"), str) else None,
                    user_id=user_id.strip(),
                    user_name=str(entry.get("UserName") or ""),
                    series_id=series_id.strip(),
                    series_name=str(
                        now_playing.get("SeriesName") or now_playing.get("Name") or "Unknown Series"
                    ),
                    season_number=season_number,
                    episode_number=episode_number,
                    episode_number_end=_as_int(now_playing.get("IndexNumberEnd")),
                    runtime_ticks=_as_int(now_playing.get("RunTimeTicks")),
                    position_ticks=position_ticks,
                    is_paused=is_paused,
                )
            )

        return sessions

    def get_series_tmdb_id(self, series_id: str) -> int | None:
        """Resolve a Jellyfin series ID to its TMDB ID via GET /Items?ids=...&fields=ProviderIds."""
        cache_key = normalize_jellyfin_id(series_id)
        now = self._clock()
        if self._series_cache_ttl > 0:
            cached = self._series_tmdb_cache.get(cache_key)
            if cached is not None:
                tmdb_id, cached_at = cached
                if (now - cached_at) < self._series_cache_ttl:
                    return tmdb_id
                self._series_tmdb_cache.pop(cache_key, None)

        data = self._request_json(
            "GET",
            "/Items",
            params={"ids": series_id, "fields": "ProviderIds"},
        )
        if not isinstance(data, dict):
            raise JellyfinError("Unexpected response format from Jellyfin /Items")

        items = data.get("Items")
        if not isinstance(items, list) or not items:
            return None

        series_item = items[0]
        if not isinstance(series_item, dict):
            return None

        provider_ids = series_item.get("ProviderIds")
        if not isinstance(provider_ids, dict):
            return None

        raw_tmdb: Any = None
        for key, value in provider_ids.items():
            if isinstance(key, str) and key.lower() == "tmdb":
                raw_tmdb = value
                break

        if raw_tmdb is None:
            return None

        try:
            tmdb_id = int(str(raw_tmdb).strip())
        except (TypeError, ValueError):
            logger.warning(
                "Invalid non-integer TMDB ProviderId %r for Jellyfin series %s",
                raw_tmdb,
                series_id,
            )
            return None

        if tmdb_id <= 0:
            return None

        if self._series_cache_ttl > 0:
            self._series_tmdb_cache[cache_key] = (tmdb_id, now)
        return tmdb_id
