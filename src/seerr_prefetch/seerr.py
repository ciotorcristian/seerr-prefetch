"""Seerr API client for TV metadata, user mapping, and season requests."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from enum import IntEnum
from typing import Any, Literal

import httpx

from seerr_prefetch.config import normalize_jellyfin_id

logger = logging.getLogger(__name__)

_USER_PAGE_SIZE = 100
_MAX_USER_PAGES = 1000


class MediaStatus(IntEnum):
    """Verified Seerr MediaStatus enum (server/constants/media.ts)."""

    UNKNOWN = 1
    PENDING = 2
    PROCESSING = 3
    PARTIALLY_AVAILABLE = 4
    AVAILABLE = 5
    BLOCKLISTED = 6
    DELETED = 7


class MediaRequestStatus(IntEnum):
    """Verified Seerr MediaRequestStatus enum (server/constants/media.ts)."""

    PENDING = 1
    APPROVED = 2
    DECLINED = 3
    FAILED = 4
    COMPLETED = 5


class SeerrError(Exception):
    """Raised on transient or unexpected Seerr API failures."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class TmdbSeasonInfo:
    """TMDB season metadata returned in GET /api/v1/tv/{tvId} -> seasons[]."""

    season_number: int
    episode_count: int
    air_date: str | None
    name: str = ""


@dataclass(frozen=True)
class SeerrSeasonStatus:
    """Seerr tracked season availability in mediaInfo.seasons[]."""

    season_number: int
    status: int
    status_4k: int

    def status_for_tier(self, is_4k: bool) -> int:
        return self.status_4k if is_4k else self.status


@dataclass(frozen=True)
class SeerrSeasonRequest:
    """Per-season entry inside mediaInfo.requests[].seasons[]."""

    season_number: int
    status: int


@dataclass(frozen=True)
class SeerrMediaRequest:
    """Request entry inside mediaInfo.requests[]."""

    id: int
    status: int
    is_4k: bool
    seasons: tuple[SeerrSeasonRequest, ...]


@dataclass(frozen=True)
class SeerrMediaInfo:
    """Seerr mediaInfo object on GET /api/v1/tv/{tvId}."""

    status: int
    status_4k: int
    seasons: tuple[SeerrSeasonStatus, ...]
    requests: tuple[SeerrMediaRequest, ...]

    def status_for_tier(self, is_4k: bool) -> int:
        return self.status_4k if is_4k else self.status


@dataclass(frozen=True)
class SeerrTvDetails:
    """Verified subset of GET /api/v1/tv/{tvId}."""

    tmdb_id: int
    name: str
    number_of_seasons: int
    seasons: tuple[TmdbSeasonInfo, ...]
    media_info: SeerrMediaInfo | None

    def get_season(self, season_number: int) -> TmdbSeasonInfo | None:
        for season in self.seasons:
            if season.season_number == season_number:
                return season
        return None


@dataclass(frozen=True)
class SeerrAuthInfo:
    """Authenticated user metadata from GET /api/v1/auth/me."""

    user_id: int
    display_name: str


@dataclass(frozen=True)
class SeerrRequestResult:
    """Outcome of POST /api/v1/request."""

    outcome: Literal["created", "already_available", "duplicate", "forbidden"]
    status_code: int
    request_id: int | None = None
    message: str | None = None


def build_season_request_payload(
    *,
    tmdb_id: int,
    season_number: int,
    is_4k: bool = False,
    user_id: int | None = None,
    server_id: int | None = None,
    profile_id: int | None = None,
    root_folder: str | None = None,
) -> dict[str, Any]:
    """Build a verified POST /api/v1/request JSON payload, omitting unset optional fields."""
    payload: dict[str, Any] = {
        "mediaType": "tv",
        "mediaId": tmdb_id,
        "seasons": [season_number],
        "is4k": is_4k,
    }
    if user_id is not None:
        payload["userId"] = user_id
    if server_id is not None:
        payload["serverId"] = server_id
    if profile_id is not None:
        payload["profileId"] = profile_id
    if root_folder is not None:
        payload["rootFolder"] = root_folder
    return payload


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    return default


def _extract_iso_date(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    candidate = text[:10]
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return None
    return candidate


def _extract_error_message(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if isinstance(body, dict):
        for key in ("message", "error"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


class SeerrClient:
    """HTTP client for Seerr's REST API using X-Api-Key auth."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        user_cache_ttl: int = 3600,
        user_cache_refresh_cooldown: int = 60,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._user_cache_ttl = user_cache_ttl
        self._user_cache_refresh_cooldown = user_cache_refresh_cooldown
        self._clock = clock

        self._user_map: dict[str, int] = {}
        self._user_cache_loaded_at: float | None = None
        self._last_miss_refresh_at: float | None = None

        headers = {
            "X-Api-Key": api_key,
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

    def __enter__(self) -> SeerrClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        try:
            return self._client.request(method, path, params=params, json=json_body)
        except httpx.TimeoutException as exc:
            raise SeerrError(f"Seerr request to {path} timed out") from exc
        except httpx.RequestError as exc:
            raise SeerrError(f"Seerr connection error on {path}: {exc.__class__.__name__}") from exc

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._send("GET", path, params=params)

        if response.status_code in (401, 403):
            detail = _extract_error_message(response)
            suffix = f": {detail}" if detail else ""
            raise SeerrError(
                f"Seerr authentication/permission failed on {path} (HTTP {response.status_code}){suffix}",
                status_code=response.status_code,
            )
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            hint = f" (Retry-After: {retry_after})" if retry_after else ""
            raise SeerrError(
                f"Seerr rate limited request to {path} (HTTP 429){hint}",
                status_code=429,
            )
        if response.status_code >= 400:
            detail = _extract_error_message(response)
            suffix = f": {detail}" if detail else ""
            raise SeerrError(
                f"Seerr returned HTTP {response.status_code} on {path}{suffix}",
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise SeerrError(
                f"Seerr returned non-JSON response on {path} (check SEERR_URL or reverse proxy)"
            ) from exc

    def check_connection(self) -> SeerrAuthInfo:
        """Verify Seerr connectivity and API key via GET /api/v1/auth/me."""
        data = self._get_json("/api/v1/auth/me")
        if not isinstance(data, dict) or not isinstance(data.get("id"), int):
            raise SeerrError("Unexpected response format from Seerr /api/v1/auth/me")
        display_name = str(
            data.get("displayName")
            or data.get("username")
            or data.get("jellyfinUsername")
            or data.get("email")
            or f"user#{data['id']}"
        )
        return SeerrAuthInfo(user_id=data["id"], display_name=display_name)

    def get_tv_details(self, tmdb_id: int) -> SeerrTvDetails:
        """Fetch TMDB season metadata and Seerr mediaInfo via GET /api/v1/tv/{tvId}."""
        data = self._get_json(f"/api/v1/tv/{tmdb_id}")
        if not isinstance(data, dict):
            raise SeerrError(f"Unexpected response format from Seerr /api/v1/tv/{tmdb_id}")

        parsed_seasons: list[TmdbSeasonInfo] = []
        raw_seasons = data.get("seasons")
        if isinstance(raw_seasons, list):
            for item in raw_seasons:
                if not isinstance(item, dict):
                    continue
                season_num = item.get("seasonNumber")
                if isinstance(season_num, bool) or not isinstance(season_num, int):
                    continue
                air_date_raw = item.get("airDate")
                air_date = (
                    air_date_raw.strip()
                    if isinstance(air_date_raw, str) and air_date_raw.strip()
                    else None
                )
                parsed_seasons.append(
                    TmdbSeasonInfo(
                        season_number=season_num,
                        episode_count=_as_int(item.get("episodeCount"), 0),
                        air_date=air_date,
                        name=str(item.get("name") or f"Season {season_num}"),
                    )
                )

        media_info = _parse_media_info(data.get("mediaInfo"))
        number_of_seasons = _as_int(
            data.get("numberOfSeasons"),
            _as_int(data.get("numberOfSeason"), len(parsed_seasons)),
        )

        return SeerrTvDetails(
            tmdb_id=_as_int(data.get("id"), tmdb_id),
            name=str(data.get("name") or f"TMDB {tmdb_id}"),
            number_of_seasons=number_of_seasons,
            seasons=tuple(parsed_seasons),
            media_info=media_info,
        )

    def get_season_air_date(self, tmdb_id: int, season_number: int) -> str | None:
        """Resolve a season's air date via GET /api/v1/tv/{tvId}/season/{seasonNumber}.

        Seerr's TVDB provider hardcodes ``air_date: ''`` on ``GET /api/v1/tv/{tvId}``
        (server/api/tvdb/index.ts), so falling back to the season detail endpoint
        recovers ``airDate`` (or the earliest episode ``airDate``) when missing.
        """
        data = self._get_json(f"/api/v1/tv/{tmdb_id}/season/{season_number}")
        if not isinstance(data, dict):
            raise SeerrError(
                f"Unexpected response format from Seerr /api/v1/tv/{tmdb_id}/season/{season_number}"
            )

        season_air_date = _extract_iso_date(data.get("airDate"))
        if season_air_date is not None:
            return season_air_date

        episode_dates: list[str] = []
        raw_episodes = data.get("episodes")
        if isinstance(raw_episodes, list):
            for ep in raw_episodes:
                if not isinstance(ep, dict):
                    continue
                ep_date = _extract_iso_date(ep.get("airDate"))
                if ep_date is not None:
                    episode_dates.append(ep_date)

        return min(episode_dates) if episode_dates else None

    def refresh_user_map(self) -> dict[str, int]:
        """Fetch all Seerr users via paginated GET /api/v1/user and rebuild the Jellyfin user map."""
        user_map: dict[str, int] = {}
        skip = 0

        for _ in range(_MAX_USER_PAGES):
            data = self._get_json(
                "/api/v1/user",
                params={"take": _USER_PAGE_SIZE, "skip": skip},
            )
            if not isinstance(data, dict):
                raise SeerrError("Unexpected response format from Seerr /api/v1/user")

            results = data.get("results")
            if not isinstance(results, list) or not results:
                break

            for entry in results:
                if not isinstance(entry, dict):
                    continue
                seerr_id = entry.get("id")
                jf_user_id = entry.get("jellyfinUserId")
                if (
                    isinstance(seerr_id, int)
                    and not isinstance(seerr_id, bool)
                    and isinstance(jf_user_id, str)
                    and jf_user_id.strip()
                ):
                    user_map[normalize_jellyfin_id(jf_user_id)] = seerr_id

            skip += len(results)

            page_info = data.get("pageInfo")
            if isinstance(page_info, dict):
                total_results = _as_int(page_info.get("results"), -1)
                page = _as_int(page_info.get("page"), 0)
                pages = _as_int(page_info.get("pages"), 0)
                if total_results >= 0 and skip >= total_results:
                    break
                if pages > 0 and page >= pages:
                    break
            elif len(results) < _USER_PAGE_SIZE:
                break

        self._user_map = user_map
        self._user_cache_loaded_at = self._clock()
        logger.debug("Refreshed Seerr user map: %d Jellyfin-linked user(s)", len(user_map))
        return dict(user_map)

    def resolve_seerr_user_id(self, jellyfin_user_id: str) -> int | None:
        """Map a Jellyfin UserId to a Seerr user ID with TTL caching and miss-refresh cooldown."""
        normalized_id = normalize_jellyfin_id(jellyfin_user_id)
        now = self._clock()
        refreshed_this_call = False

        if (
            self._user_cache_loaded_at is None
            or (now - self._user_cache_loaded_at) >= self._user_cache_ttl
        ):
            self.refresh_user_map()
            refreshed_this_call = True

        seerr_user_id = self._user_map.get(normalized_id)
        if seerr_user_id is not None:
            return seerr_user_id

        if not refreshed_this_call:
            can_refresh = (
                self._last_miss_refresh_at is None
                or (now - self._last_miss_refresh_at) >= self._user_cache_refresh_cooldown
            )
            if can_refresh:
                logger.debug(
                    "Jellyfin user %s not in Seerr user cache; refreshing once per cooldown",
                    jellyfin_user_id,
                )
                self._last_miss_refresh_at = now
                self.refresh_user_map()
                return self._user_map.get(normalized_id)

        return None

    def create_season_request(self, payload: dict[str, Any]) -> SeerrRequestResult:
        """Submit POST /api/v1/request and classify verified Seerr response codes."""
        response = self._send("POST", "/api/v1/request", json_body=payload)
        status = response.status_code

        if status in (200, 201):
            request_id: int | None = None
            try:
                body = response.json()
                if isinstance(body, dict) and isinstance(body.get("id"), int):
                    request_id = body["id"]
            except ValueError:
                pass
            return SeerrRequestResult(
                outcome="created",
                status_code=status,
                request_id=request_id,
            )

        if status == 202:
            # Verified in server/routes/request.ts: NoSeasonsAvailableError returns HTTP 202.
            return SeerrRequestResult(
                outcome="already_available",
                status_code=status,
                message=_extract_error_message(response) or "No seasons available to request",
            )

        if status == 409:
            # Verified in server/routes/request.ts: DuplicateMediaRequestError returns HTTP 409.
            return SeerrRequestResult(
                outcome="duplicate",
                status_code=status,
                message=_extract_error_message(response) or "Duplicate media request",
            )

        if status == 403:
            # RequestPermissionError, QuotaRestrictedError, BlocklistedMediaError, or invalid API key.
            return SeerrRequestResult(
                outcome="forbidden",
                status_code=status,
                message=_extract_error_message(response) or "Forbidden",
            )

        if status == 429:
            retry_after = response.headers.get("Retry-After")
            hint = f" (Retry-After: {retry_after})" if retry_after else ""
            raise SeerrError(
                f"Seerr rate limited POST /api/v1/request (HTTP 429){hint}",
                status_code=429,
            )

        detail = _extract_error_message(response)
        suffix = f": {detail}" if detail else ""
        raise SeerrError(
            f"Seerr returned HTTP {status} on POST /api/v1/request{suffix}",
            status_code=status,
        )


def _parse_media_info(raw: Any) -> SeerrMediaInfo | None:
    if not isinstance(raw, dict):
        return None

    seasons: list[SeerrSeasonStatus] = []
    raw_seasons = raw.get("seasons")
    if isinstance(raw_seasons, list):
        for item in raw_seasons:
            if not isinstance(item, dict):
                continue
            season_num = item.get("seasonNumber")
            if isinstance(season_num, bool) or not isinstance(season_num, int):
                continue
            seasons.append(
                SeerrSeasonStatus(
                    season_number=season_num,
                    status=_as_int(item.get("status"), MediaStatus.UNKNOWN),
                    status_4k=_as_int(item.get("status4k"), MediaStatus.UNKNOWN),
                )
            )

    requests: list[SeerrMediaRequest] = []
    raw_requests = raw.get("requests")
    if isinstance(raw_requests, list):
        for req in raw_requests:
            if not isinstance(req, dict):
                continue
            req_seasons: list[SeerrSeasonRequest] = []
            raw_req_seasons = req.get("seasons")
            if isinstance(raw_req_seasons, list):
                for rs in raw_req_seasons:
                    if not isinstance(rs, dict):
                        continue
                    sn = rs.get("seasonNumber")
                    if isinstance(sn, bool) or not isinstance(sn, int):
                        continue
                    req_seasons.append(
                        SeerrSeasonRequest(
                            season_number=sn,
                            status=_as_int(rs.get("status"), MediaRequestStatus.PENDING),
                        )
                    )
            requests.append(
                SeerrMediaRequest(
                    id=_as_int(req.get("id"), 0),
                    status=_as_int(req.get("status"), MediaRequestStatus.PENDING),
                    is_4k=bool(req.get("is4k", False)),
                    seasons=tuple(req_seasons),
                )
            )

    return SeerrMediaInfo(
        status=_as_int(raw.get("status"), MediaStatus.UNKNOWN),
        status_4k=_as_int(raw.get("status4k"), MediaStatus.UNKNOWN),
        seasons=tuple(seasons),
        requests=tuple(requests),
    )
