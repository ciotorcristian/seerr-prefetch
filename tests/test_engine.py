"""Comprehensive unit tests for PrefetchEngine trigger rules, guards, caching, and resilience."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest

from seerr_prefetch.config import Settings
from seerr_prefetch.engine import PrefetchEngine
from seerr_prefetch.jellyfin import JellyfinClient
from seerr_prefetch.seerr import MediaRequestStatus, MediaStatus, SeerrClient


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "JELLYFIN_URL": "http://jellyfin:8096",
        "JELLYFIN_API_KEY": "jf-test-key",
        "SEERR_URL": "http://seerr:5055",
        "SEERR_API_KEY": "seerr-test-key",
        "POLL_INTERVAL": 60,
        "REMAINING_EPISODES": 2,
        "MIN_WATCH_PERCENT": 10.0,
        "ALLOW_UNAIRED_SEASONS": False,
        "UNAIRED_LOOKAHEAD_DAYS": 0,
        "RETRY_DECLINED": False,
        "REQUIRE_LINKED_USER": True,
        "CACHE_TTL_SECONDS": 21600,
        "DRY_RUN": False,
    }
    data.update(overrides)
    return Settings.model_validate(data)


def _jf_episode_session(
    *,
    user_id: str = "08ba1929-681e-4b24-929b-9245852f65c0",
    user_name: str = "Alice",
    series_id: str = "series-1",
    series_name: str = "Severance",
    season: int = 1,
    episode: int = 8,
    episode_end: int | None = None,
    runtime_ticks: int | None = 30_000_000_000,
    position_ticks: int | None = 15_000_000_000,
    item_type: str = "Episode",
) -> dict[str, Any]:
    now_playing: dict[str, Any] = {
        "Type": item_type,
        "SeriesId": series_id,
        "SeriesName": series_name,
        "ParentIndexNumber": season,
        "IndexNumber": episode,
    }
    if episode_end is not None:
        now_playing["IndexNumberEnd"] = episode_end
    if runtime_ticks is not None:
        now_playing["RunTimeTicks"] = runtime_ticks

    play_state: dict[str, Any] = {"IsPaused": False}
    if position_ticks is not None:
        play_state["PositionTicks"] = position_ticks

    return {
        "Id": "sess-1",
        "UserId": user_id,
        "UserName": user_name,
        "PlayState": play_state,
        "NowPlayingItem": now_playing,
    }


def _seerr_tv_json(
    *,
    tmdb_id: int = 95396,
    name: str = "Severance",
    seasons: list[dict[str, Any]] | None = None,
    media_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if seasons is None:
        seasons = [
            {
                "id": 101,
                "seasonNumber": 1,
                "episodeCount": 10,
                "airDate": "2022-02-18",
                "name": "Season 1",
            },
            {
                "id": 102,
                "seasonNumber": 2,
                "episodeCount": 10,
                "airDate": "2025-01-17",
                "name": "Season 2",
            },
        ]
    body: dict[str, Any] = {
        "id": tmdb_id,
        "name": name,
        "numberOfSeasons": len([s for s in seasons if s["seasonNumber"] > 0]),
        "seasons": seasons,
    }
    if media_info is not None:
        body["mediaInfo"] = media_info
    return body


class Harness:
    """Mock Jellyfin + Seerr HTTP test harness backed by httpx.MockTransport."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        sessions: list[dict[str, Any]] | None = None,
        series_provider_ids: dict[str, dict[str, str]] | None = None,
        tv_by_id: dict[int, dict[str, Any]] | None = None,
        season_details_by_key: dict[tuple[int, int], dict[str, Any]] | None = None,
        seerr_users: list[dict[str, Any]] | None = None,
        today: date = date(2026, 5, 10),
    ) -> None:
        self.settings = settings or _make_settings()
        self.sessions: list[dict[str, Any]] = sessions if sessions is not None else []
        self.series_provider_ids: dict[str, dict[str, str]] = (
            series_provider_ids
            if series_provider_ids is not None
            else {"series-1": {"Tmdb": "95396", "Tvdb": "371980"}}
        )
        self.tv_by_id: dict[int, dict[str, Any]] = (
            tv_by_id if tv_by_id is not None else {95396: _seerr_tv_json()}
        )
        self.season_details_by_key: dict[tuple[int, int], dict[str, Any]] = (
            season_details_by_key if season_details_by_key is not None else {}
        )
        self.seerr_users: list[dict[str, Any]] = (
            seerr_users
            if seerr_users is not None
            else [
                {
                    "id": 4,
                    "jellyfinUsername": "alice",
                    "jellyfinUserId": "08ba1929681e4b24929b9245852f65c0",
                }
            ]
        )
        self.today = today
        self.clock = FakeClock()

        self.jf_fail_status: int | None = None
        self.jf_timeout: bool = False
        self.seerr_tv_fail_status: int | None = None
        self.seerr_post_fail_status: int | None = None
        self.seerr_post_timeout: bool = False

        self.seerr_tv_calls = 0
        self.seerr_season_calls = 0
        self.seerr_user_calls = 0
        self.seerr_post_payloads: list[dict[str, Any]] = []
        self.webhook_payloads: list[dict[str, Any]] = []

        self.jellyfin = JellyfinClient(
            self.settings.jellyfin_url,
            self.settings.jellyfin_api_key.get_secret_value(),
            http_client=httpx.Client(
                base_url=self.settings.jellyfin_url,
                transport=httpx.MockTransport(self._handle_jellyfin),
            ),
            clock=self.clock,
        )
        self.seerr = SeerrClient(
            self.settings.seerr_url,
            self.settings.seerr_api_key.get_secret_value(),
            user_cache_ttl=self.settings.user_cache_ttl,
            user_cache_refresh_cooldown=self.settings.user_cache_refresh_cooldown,
            http_client=httpx.Client(
                base_url=self.settings.seerr_url,
                transport=httpx.MockTransport(self._handle_seerr),
            ),
            clock=self.clock,
        )
        self.webhook_client = httpx.Client(transport=httpx.MockTransport(self._handle_webhook))
        self.engine = PrefetchEngine(
            self.settings,
            self.jellyfin,
            self.seerr,
            clock=self.clock,
            today_fn=lambda: self.today,
            webhook_client=self.webhook_client,
        )

    def _handle_jellyfin(self, request: httpx.Request) -> httpx.Response:
        if self.jf_timeout:
            raise httpx.ReadTimeout("jf timeout", request=request)
        if self.jf_fail_status is not None:
            return httpx.Response(self.jf_fail_status, json={"error": "boom"})

        if request.url.path == "/Sessions":
            return httpx.Response(200, json=self.sessions)

        if request.url.path == "/Items":
            series_id = request.url.params.get("ids", "")
            provider_ids = self.series_provider_ids.get(series_id)
            if provider_ids is None:
                return httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": series_id,
                            "Name": "Series",
                            "ProviderIds": provider_ids,
                        }
                    ],
                    "TotalRecordCount": 1,
                },
            )

        raise AssertionError(f"Unexpected Jellyfin request: {request.method} {request.url}")

    def _handle_seerr(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/api/v1/tv/"):
            parts = request.url.path.removeprefix("/api/v1/tv/").split("/")
            if len(parts) == 3 and parts[1] == "season":
                self.seerr_season_calls += 1
                key = (int(parts[0]), int(parts[2]))
                return httpx.Response(
                    200,
                    json=self.season_details_by_key.get(key, {"airDate": None, "episodes": []}),
                )
            self.seerr_tv_calls += 1
            if self.seerr_tv_fail_status is not None:
                return httpx.Response(self.seerr_tv_fail_status, json={"message": "server error"})
            tmdb_id = int(parts[0])
            return httpx.Response(200, json=self.tv_by_id[tmdb_id])

        if request.method == "GET" and request.url.path == "/api/v1/user":
            self.seerr_user_calls += 1
            return httpx.Response(
                200,
                json={
                    "pageInfo": {
                        "page": 1,
                        "pages": 1,
                        "pageSize": 100,
                        "results": len(self.seerr_users),
                    },
                    "results": self.seerr_users,
                },
            )

        if request.method == "POST" and request.url.path == "/api/v1/request":
            if self.seerr_post_timeout:
                raise httpx.ReadTimeout("seerr post timeout", request=request)
            if self.seerr_post_fail_status is not None:
                return httpx.Response(
                    self.seerr_post_fail_status,
                    json={"message": "upstream failure"},
                )
            body = json.loads(request.content.decode("utf-8"))
            self.seerr_post_payloads.append(body)
            return httpx.Response(
                201,
                json={"id": 42, "status": MediaRequestStatus.APPROVED},
            )

        raise AssertionError(f"Unexpected Seerr request: {request.method} {request.url}")

    def _handle_webhook(self, request: httpx.Request) -> httpx.Response:
        self.webhook_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})


def test_triggers_at_remaining_threshold_and_skips_above_threshold() -> None:
    # Season 1 has 10 episodes; REMAINING_EPISODES = 2.
    # Watching E07 -> remaining = 3 (> 2) -> no-op.
    h = Harness(sessions=[_jf_episode_session(season=1, episode=7)])
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["above_threshold"]
    assert h.seerr_post_payloads == []

    # Advance to E08 -> remaining = 2 (<= 2) -> triggers immediately (above_threshold was not cached).
    h.sessions = [_jf_episode_session(season=1, episode=8)]
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["requested"]
    assert res[0].request_id == 42
    assert h.seerr_post_payloads == [
        {
            "mediaType": "tv",
            "mediaId": 95396,
            "seasons": [2],
            "is4k": False,
            "userId": 4,
        }
    ]


def test_min_watch_percent_accidental_click_guard_and_missing_runtime() -> None:
    # 5% watched (< 10%) -> skipped before contacting Seerr.
    h = Harness(
        sessions=[
            _jf_episode_session(
                episode=9,
                runtime_ticks=100_000_000,
                position_ticks=5_000_000,
            )
        ]
    )
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["below_min_watch_percent"]
    assert h.seerr_tv_calls == 0

    # Missing RunTimeTicks with MIN_WATCH_PERCENT=10 -> gracefully skipped (no crash).
    h.sessions = [_jf_episode_session(episode=9, runtime_ticks=None, position_ticks=5_000_000)]
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["below_min_watch_percent"]
    assert h.seerr_tv_calls == 0

    # 10% watched -> passes guard and requests.
    h.sessions = [
        _jf_episode_session(
            episode=9,
            runtime_ticks=100_000_000,
            position_ticks=10_000_000,
        )
    ]
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["requested"]

    # MIN_WATCH_PERCENT=0 allows missing RunTimeTicks.
    h_zero = Harness(
        settings=_make_settings(MIN_WATCH_PERCENT=0.0),
        sessions=[_jf_episode_session(episode=9, runtime_ticks=None, position_ticks=None)],
    )
    res_zero = h_zero.engine.poll_once()
    assert [r.action for r in res_zero] == ["requested"]


def test_multi_episode_index_number_end_triggers_using_max() -> None:
    # 10-episode season, watching combined file S01E07-E08 -> effective episode is 8 (remaining=2 <= 2).
    h = Harness(sessions=[_jf_episode_session(season=1, episode=7, episode_end=8)])
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["requested"]
    assert len(h.seerr_post_payloads) == 1


def test_season_zero_specials_are_ignored() -> None:
    h = Harness(sessions=[_jf_episode_session(season=0, episode=1)])
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["specials_ignored"]
    assert h.seerr_tv_calls == 0
    assert h.seerr_post_payloads == []


def test_incomplete_local_jellyfin_season_uses_authoritative_tmdb_count() -> None:
    # Even if Jellyfin only has episodes 1..3 locally and user is on E03,
    # TMDB reports 12 episodes in Season 1 -> remaining = 9 > 2 -> NO request!
    tv = _seerr_tv_json(
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 12, "airDate": "2022-01-01", "name": "S1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 12, "airDate": "2023-01-01", "name": "S2"},
        ]
    )
    h = Harness(
        sessions=[_jf_episode_session(season=1, episode=3)],
        tv_by_id={95396: tv},
    )
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["above_threshold"]
    assert h.seerr_post_payloads == []


def test_missing_tmdb_provider_id_skips_cleanly() -> None:
    h = Harness(
        sessions=[_jf_episode_session(season=1, episode=9)],
        series_provider_ids={"series-1": {"Tvdb": "371980"}},
    )
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["missing_tmdb_id"]
    assert h.seerr_tv_calls == 0


def test_missing_next_season_and_zero_episode_season() -> None:
    # Watching final season (S02) when S03 does not exist.
    h = Harness(sessions=[_jf_episode_session(season=2, episode=9)])
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["no_next_season"]
    assert h.seerr_post_payloads == []

    # Next season exists in TMDB but has episodeCount=0.
    tv_zero = _seerr_tv_json(
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 10, "airDate": "2022-01-01", "name": "S1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 0, "airDate": "2025-01-01", "name": "S2"},
        ]
    )
    h2 = Harness(
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_zero},
    )
    assert [r.action for r in h2.engine.poll_once()] == ["no_next_season"]


def test_unaired_tba_and_lookahead_days_boundaries() -> None:
    today = date(2026, 5, 10)

    # 1. TBA (airDate: null) skipped when ALLOW_UNAIRED_SEASONS=false (even with lookahead > 0).
    tv_tba = _seerr_tv_json(
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 10, "airDate": "2024-01-01", "name": "S1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 10, "airDate": None, "name": "S2"},
        ]
    )
    h_tba = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False, UNAIRED_LOOKAHEAD_DAYS=30),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_tba},
        today=today,
    )
    assert [r.action for r in h_tba.engine.poll_once()] == ["unaired_tba"]

    # 2. TBA allowed when ALLOW_UNAIRED_SEASONS=true.
    h_tba_allow = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=True),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_tba},
        today=today,
    )
    assert [r.action for r in h_tba_allow.engine.poll_once()] == ["requested"]

    # 3. Future date exact boundary with UNAIRED_LOOKAHEAD_DAYS=7 (today=2026-05-10 -> cutoff=2026-05-17).
    tv_on_cutoff = _seerr_tv_json(
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 10, "airDate": "2024-01-01", "name": "S1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 10, "airDate": "2026-05-17", "name": "S2"},
        ]
    )
    h_on_cutoff = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False, UNAIRED_LOOKAHEAD_DAYS=7),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_on_cutoff},
        today=today,
    )
    assert [r.action for r in h_on_cutoff.engine.poll_once()] == ["requested"]

    tv_past_cutoff = _seerr_tv_json(
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 10, "airDate": "2024-01-01", "name": "S1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 10, "airDate": "2026-05-18", "name": "S2"},
        ]
    )
    h_past_cutoff = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False, UNAIRED_LOOKAHEAD_DAYS=7),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_past_cutoff},
        today=today,
    )
    assert [r.action for r in h_past_cutoff.engine.poll_once()] == ["unaired_future"]
    assert h_past_cutoff.seerr_season_calls == 0


def test_tvdb_empty_air_date_falls_back_to_season_endpoint() -> None:
    """Seerr's TVDB provider returns airDate: '' on /api/v1/tv/{id}; recover via /season/{n}."""
    today = date(2026, 12, 28)
    tv_tvdb = _seerr_tv_json(
        tmdb_id=1421,
        name="Modern Family",
        seasons=[
            {"id": 1, "seasonNumber": 1, "episodeCount": 24, "airDate": "", "name": "1"},
            {"id": 2, "seasonNumber": 2, "episodeCount": 24, "airDate": "", "name": "2"},
        ],
    )

    # 1. Past season recovered from season detail endpoint -> requested!
    h_past = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False),
        sessions=[_jf_episode_session(season=1, episode=24, series_name="Modern Family")],
        series_provider_ids={"series-1": {"Tmdb": "1421"}},
        tv_by_id={1421: tv_tvdb},
        season_details_by_key={
            (1421, 2): {
                "id": 200,
                "airDate": "2010-09-22",
                "episodes": [{"episodeNumber": 1, "airDate": "2010-09-22"}],
            }
        },
        today=today,
    )
    assert [r.action for r in h_past.engine.poll_once()] == ["requested"]
    assert h_past.seerr_season_calls == 1
    assert h_past.seerr_post_payloads == [
        {
            "mediaType": "tv",
            "mediaId": 1421,
            "seasons": [2],
            "is4k": False,
            "userId": 4,
        }
    ]

    # 2. Season detail airDate empty -> earliest episode airDate recovered (future -> skipped).
    h_future = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False, UNAIRED_LOOKAHEAD_DAYS=0),
        sessions=[_jf_episode_session(season=1, episode=24, series_name="Modern Family")],
        series_provider_ids={"series-1": {"Tmdb": "1421"}},
        tv_by_id={1421: tv_tvdb},
        season_details_by_key={
            (1421, 2): {
                "id": 200,
                "airDate": "",
                "episodes": [
                    {"episodeNumber": 2, "airDate": "2027-03-08"},
                    {"episodeNumber": 1, "airDate": "2027-03-01"},
                ],
            }
        },
        today=today,
    )
    assert [r.action for r in h_future.engine.poll_once()] == ["unaired_future"]
    assert h_future.seerr_season_calls == 1
    assert h_future.seerr_post_payloads == []

    # 3. Both endpoints lack an airDate -> genuinely TBA -> skipped.
    h_tba = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=False),
        sessions=[_jf_episode_session(season=1, episode=24, series_name="Modern Family")],
        series_provider_ids={"series-1": {"Tmdb": "1421"}},
        tv_by_id={1421: tv_tvdb},
        season_details_by_key={(1421, 2): {"id": 200, "airDate": None, "episodes": []}},
        today=today,
    )
    assert [r.action for r in h_tba.engine.poll_once()] == ["unaired_tba"]
    assert h_tba.seerr_season_calls == 1

    # 4. ALLOW_UNAIRED_SEASONS=true skips fallback endpoint entirely.
    h_allow = Harness(
        settings=_make_settings(ALLOW_UNAIRED_SEASONS=True),
        sessions=[_jf_episode_session(season=1, episode=24, series_name="Modern Family")],
        series_provider_ids={"series-1": {"Tmdb": "1421"}},
        tv_by_id={1421: tv_tvdb},
        today=today,
    )
    assert [r.action for r in h_allow.engine.poll_once()] == ["requested"]
    assert h_allow.seerr_season_calls == 0


@pytest.mark.parametrize(
    ("season_status", "expected_action"),
    [
        (MediaStatus.AVAILABLE, "already_available"),
        (MediaStatus.PARTIALLY_AVAILABLE, "already_available"),
        (MediaStatus.PENDING, "already_requested"),
        (MediaStatus.PROCESSING, "already_requested"),
        (MediaStatus.BLOCKLISTED, "blocklisted"),
    ],
)
def test_existing_season_statuses_are_skipped(
    season_status: MediaStatus, expected_action: str
) -> None:
    tv = _seerr_tv_json(
        media_info={
            "status": MediaStatus.PARTIALLY_AVAILABLE,
            "status4k": MediaStatus.UNKNOWN,
            "seasons": [
                {
                    "seasonNumber": 1,
                    "status": MediaStatus.AVAILABLE,
                    "status4k": MediaStatus.UNKNOWN,
                },
                {"seasonNumber": 2, "status": int(season_status), "status4k": MediaStatus.UNKNOWN},
            ],
            "requests": [],
        }
    )
    h = Harness(sessions=[_jf_episode_session(season=1, episode=9)], tv_by_id={95396: tv})
    res = h.engine.poll_once()
    assert [r.action for r in res] == [expected_action]
    assert h.seerr_post_payloads == []


def test_4k_tier_isolation_and_deleted_season_re_requestable() -> None:
    # Non-4K S02 is AVAILABLE, but 4K S02 is UNKNOWN -> REQUEST_4K=true SHOULD request!
    tv = _seerr_tv_json(
        media_info={
            "status": MediaStatus.AVAILABLE,
            "status4k": MediaStatus.UNKNOWN,
            "seasons": [
                {
                    "seasonNumber": 2,
                    "status": MediaStatus.AVAILABLE,
                    "status4k": MediaStatus.UNKNOWN,
                }
            ],
            "requests": [
                {
                    "id": 10,
                    "status": MediaRequestStatus.COMPLETED,
                    "is4k": False,
                    "seasons": [{"seasonNumber": 2, "status": MediaRequestStatus.APPROVED}],
                }
            ],
        }
    )
    h_4k = Harness(
        settings=_make_settings(
            REQUEST_4K=True, SEERR_SERVER_ID=0, SEERR_PROFILE_ID=7, SEERR_ROOT_FOLDER="/tv-4k"
        ),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv},
    )
    res = h_4k.engine.poll_once()
    assert [r.action for r in res] == ["requested"]
    assert h_4k.seerr_post_payloads == [
        {
            "mediaType": "tv",
            "mediaId": 95396,
            "seasons": [2],
            "is4k": True,
            "userId": 4,
            "serverId": 0,
            "profileId": 7,
            "rootFolder": "/tv-4k",
        }
    ]

    # Deleted non-4K season with a prior COMPLETED request is re-requestable.
    tv_deleted = _seerr_tv_json(
        media_info={
            "status": MediaStatus.PARTIALLY_AVAILABLE,
            "status4k": MediaStatus.UNKNOWN,
            "seasons": [
                {"seasonNumber": 2, "status": MediaStatus.DELETED, "status4k": MediaStatus.UNKNOWN}
            ],
            "requests": [
                {
                    "id": 11,
                    "status": MediaRequestStatus.COMPLETED,
                    "is4k": False,
                    "seasons": [{"seasonNumber": 2, "status": MediaRequestStatus.APPROVED}],
                }
            ],
        }
    )
    h_del = Harness(
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_deleted},
    )
    assert [r.action for r in h_del.engine.poll_once()] == ["requested"]


def test_declined_request_guard_and_retry_declined_override() -> None:
    # Matches verified Seerr MediaRequestSubscriber behavior: declining resets mediaInfo.seasons[].status
    # back to UNKNOWN (1), leaving the DECLINED (3) entry in mediaInfo.requests[].
    tv_declined = _seerr_tv_json(
        media_info={
            "status": MediaStatus.PARTIALLY_AVAILABLE,
            "status4k": MediaStatus.UNKNOWN,
            "seasons": [
                {"seasonNumber": 2, "status": MediaStatus.UNKNOWN, "status4k": MediaStatus.UNKNOWN}
            ],
            "requests": [
                {
                    "id": 22,
                    "status": MediaRequestStatus.DECLINED,
                    "is4k": False,
                    "seasons": [{"seasonNumber": 2, "status": MediaRequestStatus.DECLINED}],
                }
            ],
        }
    )

    h_skip = Harness(
        settings=_make_settings(RETRY_DECLINED=False),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_declined},
    )
    assert [r.action for r in h_skip.engine.poll_once()] == ["declined"]
    assert h_skip.seerr_post_payloads == []

    h_retry = Harness(
        settings=_make_settings(RETRY_DECLINED=True),
        sessions=[_jf_episode_session(season=1, episode=9)],
        tv_by_id={95396: tv_declined},
    )
    assert [r.action for r in h_retry.engine.poll_once()] == ["requested"]
    assert len(h_retry.seerr_post_payloads) == 1


def test_user_include_exclude_filters_and_unlinked_attribution_modes() -> None:
    # INCLUDED_USERS matches case-insensitively by username; EXCLUDED_USERS overrides inclusion.
    h_filter = Harness(
        settings=_make_settings(INCLUDED_USERS="alice,bob", EXCLUDED_USERS="BOB"),
        sessions=[
            _jf_episode_session(
                user_name="Charlie", user_id="cccc1111222233334444555566667777", episode=9
            ),
            _jf_episode_session(
                user_name="bob", user_id="bbbb1111222233334444555566667777", episode=9
            ),
            _jf_episode_session(user_name="ALICE", episode=9),
        ],
    )
    res = h_filter.engine.poll_once()
    assert [r.action for r in res] == ["user_filtered", "user_filtered", "requested"]
    assert len(h_filter.seerr_post_payloads) == 1

    # Unlinked user with REQUIRE_LINKED_USER=true and no fallback -> skip.
    unlinked_sess = _jf_episode_session(
        user_id="99999999-8888-7777-6666-555555555555",
        user_name="Guest",
        episode=9,
    )
    h_unlinked_skip = Harness(
        settings=_make_settings(REQUIRE_LINKED_USER=True, FALLBACK_SEERR_USER_ID=None),
        sessions=[unlinked_sess],
    )
    assert [r.action for r in h_unlinked_skip.engine.poll_once()] == ["unlinked_user"]
    assert h_unlinked_skip.seerr_post_payloads == []

    # Unlinked user with FALLBACK_SEERR_USER_ID -> submits using fallback userId.
    h_fallback = Harness(
        settings=_make_settings(REQUIRE_LINKED_USER=True, FALLBACK_SEERR_USER_ID=1),
        sessions=[unlinked_sess],
    )
    assert [r.action for r in h_fallback.engine.poll_once()] == ["requested"]
    assert h_fallback.seerr_post_payloads[0]["userId"] == 1

    # Unlinked user with REQUIRE_LINKED_USER=false and no fallback -> omits userId (API default user).
    h_default_user = Harness(
        settings=_make_settings(REQUIRE_LINKED_USER=False, FALLBACK_SEERR_USER_ID=None),
        sessions=[unlinked_sess],
    )
    assert [r.action for r in h_default_user.engine.poll_once()] == ["requested"]
    assert "userId" not in h_default_user.seerr_post_payloads[0]


def test_decision_cache_hit_and_ttl_expiry() -> None:
    h = Harness(
        settings=_make_settings(CACHE_TTL_SECONDS=300),
        sessions=[_jf_episode_session(season=1, episode=8)],
    )

    first = h.engine.poll_once()
    assert first[0].action == "requested"
    assert first[0].cached is False
    assert h.seerr_tv_calls == 1
    assert len(h.seerr_post_payloads) == 1

    # Next poll during binge session (even on E09 of same season) hits decision cache -> 0 Seerr calls.
    h.clock.advance(60)
    h.sessions = [_jf_episode_session(season=1, episode=9)]
    second = h.engine.poll_once()
    assert second[0].action == "requested"
    assert second[0].cached is True
    assert h.seerr_tv_calls == 1
    assert len(h.seerr_post_payloads) == 1

    # After TTL expires, engine re-queries Seerr.
    h.clock.advance(241)
    third = h.engine.poll_once()
    assert third[0].cached is False
    assert h.seerr_tv_calls == 2
    assert len(h.seerr_post_payloads) == 2


def test_dry_run_performs_lookups_without_posting_or_firing_webhook() -> None:
    h = Harness(
        settings=_make_settings(
            DRY_RUN=True,
            WEBHOOK_URL="https://hooks.example.com/notify",
        ),
        sessions=[_jf_episode_session(season=1, episode=9)],
    )
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["dry_run"]
    assert res[0].payload == {
        "mediaType": "tv",
        "mediaId": 95396,
        "seasons": [2],
        "is4k": False,
        "userId": 4,
    }
    assert h.seerr_tv_calls == 1
    assert h.seerr_user_calls == 1
    assert h.seerr_post_payloads == []
    assert h.webhook_payloads == []


def test_webhook_fires_on_successful_request() -> None:
    h = Harness(
        settings=_make_settings(WEBHOOK_URL="https://hooks.example.com/notify"),
        sessions=[_jf_episode_session(season=1, episode=9)],
    )
    res = h.engine.poll_once()
    assert [r.action for r in res] == ["requested"]
    assert len(h.webhook_payloads) == 1
    event = h.webhook_payloads[0]
    assert event["event"] == "season_requested"
    assert event["tmdbId"] == 95396
    assert event["seasonNumber"] == 2
    assert event["seerrRequestId"] == 42
    assert event["seerrUserId"] == 4


def test_graceful_recovery_on_jellyfin_and_seerr_500_or_timeout() -> None:
    h = Harness(sessions=[_jf_episode_session(season=1, episode=9)])

    # 1. Jellyfin HTTP 500 -> returns empty without crashing.
    h.jf_fail_status = 500
    assert h.engine.poll_once() == []

    # 2. Jellyfin timeout -> returns empty without crashing.
    h.jf_fail_status = None
    h.jf_timeout = True
    assert h.engine.poll_once() == []

    # 3. Seerr TV HTTP 500 -> returns error result, NOT cached.
    h.jf_timeout = False
    h.seerr_tv_fail_status = 500
    res_500 = h.engine.poll_once()
    assert [r.action for r in res_500] == ["error"]

    # 4. Seerr POST timeout -> returns error result, NOT cached.
    h.seerr_tv_fail_status = None
    h.seerr_post_timeout = True
    res_timeout = h.engine.poll_once()
    assert [r.action for r in res_timeout] == ["error"]

    # 5. Services recover -> next poll succeeds and submits request!
    h.seerr_post_timeout = False
    res_ok = h.engine.poll_once()
    assert [r.action for r in res_ok] == ["requested"]
    assert len(h.seerr_post_payloads) == 1
