"""Core playback evaluation, decision caching, and Seerr request orchestration."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from seerr_prefetch.config import Settings, normalize_jellyfin_id
from seerr_prefetch.jellyfin import JellyfinClient, JellyfinError, PlaybackSession
from seerr_prefetch.seerr import (
    MediaRequestStatus,
    MediaStatus,
    SeerrClient,
    SeerrError,
    SeerrMediaInfo,
    build_season_request_payload,
)

logger = logging.getLogger(__name__)

CacheKey = tuple[int, int, bool, str]  # (tmdb_id, target_season, is_4k, normalized_jf_user_id)

_BLOCKING_SEASON_STATUSES = frozenset(
    {
        MediaStatus.PENDING,
        MediaStatus.PROCESSING,
        MediaStatus.PARTIALLY_AVAILABLE,
        MediaStatus.AVAILABLE,
        MediaStatus.BLOCKLISTED,
    }
)


@dataclass(frozen=True)
class EvaluationResult:
    """Structured outcome of evaluating one active Jellyfin playback session."""

    action: str
    series_name: str
    tmdb_id: int | None = None
    target_season: int | None = None
    seerr_user_id: int | None = None
    request_id: int | None = None
    payload: dict[str, Any] | None = None
    cached: bool = False


class DecisionCache:
    """In-memory TTL cache for season evaluation outcomes."""

    def __init__(
        self,
        ttl_seconds: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: dict[CacheKey, tuple[str, float]] = {}

    def get(self, key: CacheKey) -> str | None:
        if self._ttl_seconds <= 0:
            return None
        entry = self._entries.get(key)
        if entry is None:
            return None
        action, stored_at = entry
        if (self._clock() - stored_at) >= self._ttl_seconds:
            self._entries.pop(key, None)
            return None
        return action

    def set(self, key: CacheKey, action: str) -> None:
        if self._ttl_seconds <= 0:
            return
        now = self._clock()
        self._prune(now)
        self._entries[key] = (action, now)

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, ts) in self._entries.items() if (now - ts) >= self._ttl_seconds]
        for key in expired:
            self._entries.pop(key, None)

    def __len__(self) -> int:
        return len(self._entries)


def _parse_air_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _utc_today() -> date:
    return datetime.now(UTC).date()


class PrefetchEngine:
    """Evaluates active Jellyfin playback sessions and requests next seasons via Seerr."""

    def __init__(
        self,
        settings: Settings,
        jellyfin: JellyfinClient,
        seerr: SeerrClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        today_fn: Callable[[], date] = _utc_today,
        webhook_client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._jellyfin = jellyfin
        self._seerr = seerr
        self._clock = clock
        self._today_fn = today_fn
        self._cache = DecisionCache(settings.cache_ttl_seconds, clock=clock)
        self._webhook_client = webhook_client
        self._owns_webhook_client = False

        if self._webhook_client is None and settings.webhook_url is not None:
            timeout = httpx.Timeout(
                connect=settings.http_connect_timeout,
                read=settings.http_read_timeout,
                write=settings.http_read_timeout,
                pool=settings.http_connect_timeout,
            )
            self._webhook_client = httpx.Client(timeout=timeout)
            self._owns_webhook_client = True

    def close(self) -> None:
        if self._owns_webhook_client and self._webhook_client is not None:
            self._webhook_client.close()

    def poll_once(self) -> list[EvaluationResult]:
        """Run one full poll cycle against Jellyfin and evaluate all active TV episodes."""
        try:
            sessions = self._jellyfin.get_active_episode_sessions()
        except JellyfinError as exc:
            logger.error("Failed to fetch Jellyfin sessions: %s", exc)
            return []

        if not sessions:
            logger.debug("No active Jellyfin TV episode sessions")
            return []

        logger.debug("Found %d active Jellyfin TV episode session(s)", len(sessions))
        results: list[EvaluationResult] = []
        for session in sessions:
            try:
                result = self.evaluate_session(session)
            except (JellyfinError, SeerrError) as exc:
                logger.error(
                    "Transient error evaluating '%s' S%02dE%02d for user '%s': %s",
                    session.series_name,
                    session.season_number,
                    session.effective_episode_number,
                    session.user_name or session.user_id,
                    exc,
                )
                results.append(
                    EvaluationResult(
                        action="error",
                        series_name=session.series_name,
                    )
                )
                continue
            results.append(result)
        return results

    def evaluate_session(self, session: PlaybackSession) -> EvaluationResult:
        """Evaluate a single active TV episode session and request the next season if eligible."""
        # 1. Ignore specials (Season 0) and invalid episode indices.
        if session.season_number <= 0:
            logger.debug(
                "Ignoring specials/non-regular season S%02dE%02d of '%s'",
                session.season_number,
                session.episode_number,
                session.series_name,
            )
            return EvaluationResult(action="specials_ignored", series_name=session.series_name)

        if session.episode_number <= 0:
            logger.debug(
                "Ignoring invalid episode index %d for '%s' S%02d",
                session.episode_number,
                session.series_name,
                session.season_number,
            )
            return EvaluationResult(action="invalid_episode", series_name=session.series_name)

        # 2. User include/exclude filters.
        if not self._is_user_allowed(session):
            logger.debug(
                "Skipping '%s' S%02dE%02d: user '%s' (%s) filtered out",
                session.series_name,
                session.season_number,
                session.effective_episode_number,
                session.user_name,
                session.user_id,
            )
            return EvaluationResult(action="user_filtered", series_name=session.series_name)

        # 3. Accidental click guard (MIN_WATCH_PERCENT).
        if self._settings.min_watch_percent > 0:
            watch_pct = session.watch_percent
            if watch_pct is None:
                logger.debug(
                    "Skipping '%s' S%02dE%02d: missing RunTimeTicks/PositionTicks "
                    "(cannot verify MIN_WATCH_PERCENT=%.1f%%)",
                    session.series_name,
                    session.season_number,
                    session.effective_episode_number,
                    self._settings.min_watch_percent,
                )
                return EvaluationResult(
                    action="below_min_watch_percent",
                    series_name=session.series_name,
                )
            if watch_pct < self._settings.min_watch_percent:
                logger.debug(
                    "Skipping '%s' S%02dE%02d: watch progress %.1f%% < MIN_WATCH_PERCENT %.1f%%",
                    session.series_name,
                    session.season_number,
                    session.effective_episode_number,
                    watch_pct,
                    self._settings.min_watch_percent,
                )
                return EvaluationResult(
                    action="below_min_watch_percent",
                    series_name=session.series_name,
                )

        # 4. Resolve TMDB ID from Jellyfin series ProviderIds.
        tmdb_id = self._jellyfin.get_series_tmdb_id(session.series_id)
        if tmdb_id is None:
            logger.warning(
                "Skipping '%s' (seriesId=%s): missing TMDB ProviderId in Jellyfin",
                session.series_name,
                session.series_id,
            )
            return EvaluationResult(action="missing_tmdb_id", series_name=session.series_name)

        target_season = session.season_number + 1
        user_key = normalize_jellyfin_id(session.user_id)
        cache_key: CacheKey = (tmdb_id, target_season, self._settings.request_4k, user_key)

        # 5. Fast-path decision cache hit (avoids hammering Seerr during a binge session).
        cached_action = self._cache.get(cache_key)
        if cached_action is not None:
            logger.debug(
                "Decision cache hit for '%s' (tmdb=%d) S%02d: %s",
                session.series_name,
                tmdb_id,
                target_season,
                cached_action,
            )
            return EvaluationResult(
                action=cached_action,
                series_name=session.series_name,
                tmdb_id=tmdb_id,
                target_season=target_season,
                cached=True,
            )

        # 6. Query Seerr for authoritative TMDB season metadata and current Seerr status.
        tv_details = self._seerr.get_tv_details(tmdb_id)
        current_season_info = tv_details.get_season(session.season_number)
        if current_season_info is None or current_season_info.episode_count <= 0:
            logger.warning(
                "Skipping '%s' (tmdb=%d): current season S%02d missing or has 0 episodes in TMDB/Seerr",
                tv_details.name,
                tmdb_id,
                session.season_number,
            )
            return EvaluationResult(
                action="unknown_current_season",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
            )

        current_episode = session.effective_episode_number
        remaining = max(0, current_season_info.episode_count - current_episode)
        if remaining > self._settings.remaining_episodes:
            logger.debug(
                "Threshold not met for '%s' S%02dE%02d/%d (%d remaining > threshold %d)",
                tv_details.name,
                session.season_number,
                current_episode,
                current_season_info.episode_count,
                remaining,
                self._settings.remaining_episodes,
            )
            # Never cache above_threshold under (tmdb_id, target_season), so advancing to later
            # episodes in the same season triggers immediately.
            return EvaluationResult(
                action="above_threshold",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
            )

        logger.debug(
            "Threshold met for '%s' S%02dE%02d/%d (%d remaining <= %d); evaluating S%02d",
            tv_details.name,
            session.season_number,
            current_episode,
            current_season_info.episode_count,
            remaining,
            self._settings.remaining_episodes,
            target_season,
        )

        # 7. Confirm target_season exists in TMDB/Seerr with episodeCount > 0.
        next_season_info = tv_details.get_season(target_season)
        if next_season_info is None or next_season_info.episode_count <= 0:
            logger.info(
                "Skipping '%s' S%02d (tmdb=%d): next season does not exist or has 0 episodes on TMDB",
                tv_details.name,
                target_season,
                tmdb_id,
            )
            self._cache.set(cache_key, "no_next_season")
            return EvaluationResult(
                action="no_next_season",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
            )

        # 8. Air-date guard.
        if not self._settings.allow_unaired_seasons:
            air_date = _parse_air_date(next_season_info.air_date)
            if air_date is None:
                logger.debug(
                    "Season airDate missing on /api/v1/tv/%d for S%02d; "
                    "checking /api/v1/tv/%d/season/%d fallback",
                    tmdb_id,
                    target_season,
                    tmdb_id,
                    target_season,
                )
                air_date = _parse_air_date(self._seerr.get_season_air_date(tmdb_id, target_season))
            if air_date is None:
                logger.info(
                    "Skipping '%s' S%02d (tmdb=%d): airDate is TBA and ALLOW_UNAIRED_SEASONS=false",
                    tv_details.name,
                    target_season,
                    tmdb_id,
                )
                self._cache.set(cache_key, "unaired_tba")
                return EvaluationResult(
                    action="unaired_tba",
                    series_name=tv_details.name,
                    tmdb_id=tmdb_id,
                    target_season=target_season,
                )

            cutoff = self._today_fn() + timedelta(days=self._settings.unaired_lookahead_days)
            if air_date > cutoff:
                logger.info(
                    "Skipping '%s' S%02d (tmdb=%d): airs %s (after lookahead cutoff %s)",
                    tv_details.name,
                    target_season,
                    tmdb_id,
                    air_date.isoformat(),
                    cutoff.isoformat(),
                )
                self._cache.set(cache_key, "unaired_future")
                return EvaluationResult(
                    action="unaired_future",
                    series_name=tv_details.name,
                    tmdb_id=tmdb_id,
                    target_season=target_season,
                )

        # 9. Existing Seerr status, blocklist & declined-request guard.
        status_block = self._check_existing_seerr_status(tv_details.media_info, target_season)
        if status_block is not None:
            logger.info(
                "Skipping '%s' S%02d (tmdb=%d, 4k=%s): %s",
                tv_details.name,
                target_season,
                tmdb_id,
                self._settings.request_4k,
                status_block,
            )
            self._cache.set(cache_key, status_block)
            return EvaluationResult(
                action=status_block,
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
            )

        # 10. Resolve Seerr user attribution.
        seerr_user_id, can_submit = self._resolve_attribution(
            session, tv_details.name, target_season
        )
        if not can_submit:
            self._cache.set(cache_key, "unlinked_user")
            return EvaluationResult(
                action="unlinked_user",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
            )

        # 11. Construct verified POST /api/v1/request payload.
        payload = build_season_request_payload(
            tmdb_id=tmdb_id,
            season_number=target_season,
            is_4k=self._settings.request_4k,
            user_id=seerr_user_id,
            server_id=self._settings.seerr_server_id,
            profile_id=self._settings.seerr_profile_id,
            root_folder=self._settings.seerr_root_folder,
        )

        # 12. Dry-run mode: log exact payload without mutating Seerr.
        if self._settings.dry_run:
            logger.info(
                "[DRY RUN] Would POST /api/v1/request for '%s' S%02d (jellyfinUser='%s'): %s",
                tv_details.name,
                target_season,
                session.user_name or session.user_id,
                json.dumps(payload, sort_keys=True),
            )
            self._cache.set(cache_key, "dry_run")
            return EvaluationResult(
                action="dry_run",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
                seerr_user_id=seerr_user_id,
                payload=payload,
            )

        # 13. Submit request to Seerr.
        result = self._seerr.create_season_request(payload)

        if result.outcome == "created":
            logger.info(
                "Requested '%s' S%02d (tmdb=%d, requestId=%s, jellyfinUser='%s', seerrUserId=%s, 4k=%s)",
                tv_details.name,
                target_season,
                tmdb_id,
                result.request_id,
                session.user_name or session.user_id,
                seerr_user_id if seerr_user_id is not None else "api-default",
                self._settings.request_4k,
            )
            self._cache.set(cache_key, "requested")
            self._send_webhook(
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                season_number=target_season,
                jellyfin_user=session.user_name or session.user_id,
                seerr_user_id=seerr_user_id,
                request_id=result.request_id,
            )
            return EvaluationResult(
                action="requested",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
                seerr_user_id=seerr_user_id,
                request_id=result.request_id,
                payload=payload,
            )

        if result.outcome == "already_available":
            logger.info(
                "Seerr reported '%s' S%02d already available/covered (HTTP %d): %s",
                tv_details.name,
                target_season,
                result.status_code,
                result.message,
            )
            self._cache.set(cache_key, "already_available")
            return EvaluationResult(
                action="already_available",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
                seerr_user_id=seerr_user_id,
                payload=payload,
            )

        if result.outcome == "duplicate":
            logger.info(
                "Seerr reported duplicate request for '%s' S%02d (HTTP %d): %s",
                tv_details.name,
                target_season,
                result.status_code,
                result.message,
            )
            self._cache.set(cache_key, "already_requested")
            return EvaluationResult(
                action="already_requested",
                series_name=tv_details.name,
                tmdb_id=tmdb_id,
                target_season=target_season,
                seerr_user_id=seerr_user_id,
                payload=payload,
            )

        # outcome == "forbidden" (HTTP 403 — quota exceeded, permission denied, or blocklisted).
        logger.warning(
            "Seerr rejected request for '%s' S%02d (HTTP 403, seerrUserId=%s): %s",
            tv_details.name,
            target_season,
            seerr_user_id if seerr_user_id is not None else "api-default",
            result.message,
        )
        self._cache.set(cache_key, "forbidden")
        return EvaluationResult(
            action="forbidden",
            series_name=tv_details.name,
            tmdb_id=tmdb_id,
            target_season=target_season,
            seerr_user_id=seerr_user_id,
            payload=payload,
        )

    def _is_user_allowed(self, session: PlaybackSession) -> bool:
        candidates: set[str] = set()
        if session.user_name.strip():
            candidates.add(session.user_name.strip().lower())
        if session.user_id.strip():
            candidates.add(session.user_id.strip().lower())
            candidates.add(normalize_jellyfin_id(session.user_id))

        included = self._settings.included_user_tokens
        if included and candidates.isdisjoint(included):
            return False

        excluded = self._settings.excluded_user_tokens
        return not (excluded and not candidates.isdisjoint(excluded))

    def _check_existing_seerr_status(
        self,
        media_info: SeerrMediaInfo | None,
        target_season: int,
    ) -> str | None:
        if media_info is None:
            return None

        is_4k = self._settings.request_4k

        # Top-level blocklist check (Seerr rejects all requests on blocklisted media).
        if (
            media_info.status == MediaStatus.BLOCKLISTED
            or media_info.status_for_tier(is_4k) == MediaStatus.BLOCKLISTED
        ):
            return "blocklisted"

        # 1. Check tracked mediaInfo.seasons status for matching 4K / non-4K tier.
        for season in media_info.seasons:
            if season.season_number != target_season:
                continue
            season_status = season.status_for_tier(is_4k)
            if season_status in (MediaStatus.AVAILABLE, MediaStatus.PARTIALLY_AVAILABLE):
                return "already_available"
            if season_status in (MediaStatus.PENDING, MediaStatus.PROCESSING):
                return "already_requested"
            if season_status == MediaStatus.BLOCKLISTED:
                return "blocklisted"

        # 2. Check mediaInfo.requests for active or declined requests in the matching tier.
        has_active_request = False
        has_declined_request = False

        for req in media_info.requests:
            if req.is_4k != is_4k:
                continue
            matching_season_reqs = [sr for sr in req.seasons if sr.season_number == target_season]
            if not matching_season_reqs:
                continue

            for sr in matching_season_reqs:
                if (
                    req.status == MediaRequestStatus.DECLINED
                    or sr.status == MediaRequestStatus.DECLINED
                ):
                    has_declined_request = True
                elif req.status in (MediaRequestStatus.PENDING, MediaRequestStatus.APPROVED):
                    has_active_request = True

        if has_active_request:
            return "already_requested"

        if has_declined_request and not self._settings.retry_declined:
            return "declined"

        return None

    def _resolve_attribution(
        self,
        session: PlaybackSession,
        series_name: str,
        target_season: int,
    ) -> tuple[int | None, bool]:
        seerr_user_id = self._seerr.resolve_seerr_user_id(session.user_id)
        if seerr_user_id is not None:
            return seerr_user_id, True

        if self._settings.fallback_seerr_user_id is not None:
            logger.info(
                "Jellyfin user '%s' (%s) is not linked in Seerr; using FALLBACK_SEERR_USER_ID=%d "
                "for '%s' S%02d",
                session.user_name,
                session.user_id,
                self._settings.fallback_seerr_user_id,
                series_name,
                target_season,
            )
            return self._settings.fallback_seerr_user_id, True

        if self._settings.require_linked_user:
            logger.warning(
                "Skipping '%s' S%02d: Jellyfin user '%s' (%s) is not linked in Seerr "
                "and REQUIRE_LINKED_USER=true",
                series_name,
                target_season,
                session.user_name,
                session.user_id,
            )
            return None, False

        logger.warning(
            "Jellyfin user '%s' (%s) is not linked in Seerr; submitting '%s' S%02d "
            "under Seerr API key default user (REQUIRE_LINKED_USER=false)",
            session.user_name,
            session.user_id,
            series_name,
            target_season,
        )
        return None, True

    def _send_webhook(
        self,
        *,
        series_name: str,
        tmdb_id: int,
        season_number: int,
        jellyfin_user: str,
        seerr_user_id: int | None,
        request_id: int | None,
    ) -> None:
        if self._settings.webhook_url is None or self._webhook_client is None:
            return

        event_payload = {
            "event": "season_requested",
            "seriesName": series_name,
            "tmdbId": tmdb_id,
            "seasonNumber": season_number,
            "is4k": self._settings.request_4k,
            "jellyfinUser": jellyfin_user,
            "seerrUserId": seerr_user_id,
            "seerrRequestId": request_id,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        try:
            response = self._webhook_client.post(
                self._settings.webhook_url.get_secret_value(),
                json=event_payload,
            )
            if response.status_code >= 400:
                logger.warning(
                    "Webhook notification returned HTTP %d for '%s' S%02d",
                    response.status_code,
                    series_name,
                    season_number,
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "Webhook notification failed for '%s' S%02d: %s",
                series_name,
                season_number,
                exc.__class__.__name__,
            )
