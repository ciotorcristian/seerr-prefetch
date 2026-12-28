"""Unit tests for JellyfinClient and SeerrClient against verified API contracts."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from seerr_prefetch.jellyfin import JellyfinClient, JellyfinError
from seerr_prefetch.seerr import (
    MediaRequestStatus,
    MediaStatus,
    SeerrClient,
    SeerrError,
    build_season_request_payload,
)


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_jellyfin_auth_header_and_system_info_check() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        assert request.url.path == "/System/Info"
        return httpx.Response(
            200,
            json={"ServerName": "HomeJellyfin", "Version": "10.10.6", "Id": "srv-1"},
        )

    http_client = httpx.Client(
        base_url="http://jellyfin:8096",
        headers={"Authorization": 'MediaBrowser Token="my-jf-token"'},
        transport=httpx.MockTransport(handler),
    )
    client = JellyfinClient(
        "http://jellyfin:8096",
        "my-jf-token",
        http_client=http_client,
    )
    info = client.check_connection()
    assert info.server_name == "HomeJellyfin"
    assert info.version == "10.10.6"
    assert seen_headers["authorization"] == 'MediaBrowser Token="my-jf-token"'


def test_jellyfin_default_client_sets_mediabrowser_token_header() -> None:
    client = JellyfinClient("http://jellyfin:8096", "abc123")
    try:
        assert client._client.headers["Authorization"] == 'MediaBrowser Token="abc123"'
    finally:
        client.close()


def test_jellyfin_sessions_filters_non_episodes_and_extracts_fields() -> None:
    payload = [
        # Idle session without NowPlayingItem
        {"Id": "sess-idle", "UserId": "u1", "UserName": "alice"},
        # Movie session
        {
            "Id": "sess-movie",
            "UserId": "u1",
            "UserName": "alice",
            "NowPlayingItem": {"Type": "Movie", "Name": "Inception"},
        },
        # Music session
        {
            "Id": "sess-audio",
            "UserId": "u1",
            "UserName": "alice",
            "NowPlayingItem": {"Type": "Audio", "Name": "Track 1"},
        },
        # Live TV / Trailer session
        {
            "Id": "sess-live",
            "UserId": "u1",
            "UserName": "alice",
            "NowPlayingItem": {"Type": "TvChannel", "Name": "News"},
        },
        # Active multi-episode TV playback
        {
            "Id": "sess-tv",
            "UserId": "08ba1929-681e-4b24-929b-9245852f65c0",
            "UserName": "Alice",
            "PlayState": {"PositionTicks": 12_000_000_000, "IsPaused": False},
            "NowPlayingItem": {
                "Type": "Episode",
                "SeriesId": "series-guid-1",
                "SeriesName": "Breaking Bad",
                "ParentIndexNumber": 1,
                "IndexNumber": 6,
                "IndexNumberEnd": 7,
                "RunTimeTicks": 30_000_000_000,
            },
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/Sessions"
        return httpx.Response(200, json=payload)

    http_client = httpx.Client(
        base_url="http://jellyfin:8096",
        transport=httpx.MockTransport(handler),
    )
    client = JellyfinClient("http://jellyfin:8096", "token", http_client=http_client)
    sessions = client.get_active_episode_sessions()

    assert len(sessions) == 1
    s = sessions[0]
    assert s.user_name == "Alice"
    assert s.series_id == "series-guid-1"
    assert s.series_name == "Breaking Bad"
    assert s.season_number == 1
    assert s.episode_number == 6
    assert s.episode_number_end == 7
    assert s.effective_episode_number == 7
    assert s.watch_percent == pytest.approx(40.0)


def test_jellyfin_series_tmdb_lookup_uses_items_endpoint_and_caches_positive() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/Items"
        assert request.url.params["ids"] == "series-abc"
        assert request.url.params["fields"] == "ProviderIds"
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Id": "series-abc",
                        "Name": "Breaking Bad",
                        "ProviderIds": {"Tmdb": "1396", "Tvdb": "81189"},
                    }
                ],
                "TotalRecordCount": 1,
                "StartIndex": 0,
            },
        )

    clock = FakeClock()
    http_client = httpx.Client(
        base_url="http://jellyfin:8096",
        transport=httpx.MockTransport(handler),
    )
    client = JellyfinClient(
        "http://jellyfin:8096",
        "token",
        series_cache_ttl=300,
        http_client=http_client,
        clock=clock,
    )

    assert client.get_series_tmdb_id("series-abc") == 1396
    assert client.get_series_tmdb_id("series-abc") == 1396
    assert calls == 1

    clock.advance(301)
    assert client.get_series_tmdb_id("series-abc") == 1396
    assert calls == 2


def test_jellyfin_timeout_and_http_errors_raise_jellyfin_error() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = JellyfinClient(
        "http://jellyfin:8096",
        "secret-key-xyz",
        http_client=httpx.Client(
            base_url="http://jellyfin:8096",
            transport=httpx.MockTransport(timeout_handler),
        ),
    )
    with pytest.raises(JellyfinError, match="timed out") as exc_info:
        client.get_active_episode_sessions()
    assert "secret-key-xyz" not in str(exc_info.value)

    def error_429_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "30"})

    client_429 = JellyfinClient(
        "http://jellyfin:8096",
        "secret-key-xyz",
        http_client=httpx.Client(
            base_url="http://jellyfin:8096",
            transport=httpx.MockTransport(error_429_handler),
        ),
    )
    with pytest.raises(JellyfinError, match="429") as exc_429:
        client_429.get_active_episode_sessions()
    assert exc_429.value.status_code == 429


def test_seerr_default_client_sets_x_api_key_header() -> None:
    client = SeerrClient("http://seerr:5055", "my-seerr-key")
    try:
        assert client._client.headers["X-Api-Key"] == "my-seerr-key"
    finally:
        client.close()


def test_seerr_paginated_user_map_uuid_normalization_and_miss_cooldown() -> None:
    requests_seen: list[tuple[str, str]] = []
    include_bob = False

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/user"
        take = request.url.params.get("take", "")
        skip = request.url.params.get("skip", "")
        requests_seen.append((take, skip))

        if skip == "0":
            return httpx.Response(
                200,
                json={
                    "pageInfo": {"page": 1, "pages": 2, "pageSize": 100, "results": 102},
                    "results": [
                        {
                            "id": 1,
                            "username": "admin",
                            "jellyfinUserId": None,
                        },
                        {
                            "id": 4,
                            "jellyfinUsername": "alice",
                            # Dashless lowercase as Seerr stores after normalizeJellyfinGuid
                            "jellyfinUserId": "08ba1929681e4b24929b9245852f65c0",
                        },
                    ],
                },
            )
        page2_results: list[dict[str, Any]] = [
            {
                "id": 7,
                "jellyfinUsername": "charlie",
                "jellyfinUserId": "11111111-2222-3333-4444-555555555555",
            }
        ]
        if include_bob:
            page2_results.append(
                {
                    "id": 9,
                    "jellyfinUsername": "bob",
                    "jellyfinUserId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                }
            )
        return httpx.Response(
            200,
            json={
                "pageInfo": {"page": 2, "pages": 2, "pageSize": 100, "results": 102},
                "results": page2_results,
            },
        )

    clock = FakeClock(1000.0)
    http_client = httpx.Client(
        base_url="http://seerr:5055",
        transport=httpx.MockTransport(handler),
    )
    client = SeerrClient(
        "http://seerr:5055",
        "seerr-key",
        user_cache_ttl=3600,
        user_cache_refresh_cooldown=60,
        http_client=http_client,
        clock=clock,
    )

    # Dashed uppercase Jellyfin UUID matches dashless lowercase Seerr jellyfinUserId.
    assert client.resolve_seerr_user_id("08BA1929-681E-4B24-929B-9245852F65C0") == 4
    # Second page user is also mapped without an extra fetch.
    assert client.resolve_seerr_user_id("11111111222233334444555555555555") == 7
    assert len(requests_seen) == 2

    # Cache miss triggers a single refresh on cooldown.
    clock.advance(10)
    include_bob = True
    assert client.resolve_seerr_user_id("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee") == 9
    assert len(requests_seen) == 4

    # Another unknown user within the 60s cooldown does NOT hammer /api/v1/user.
    clock.advance(5)
    assert client.resolve_seerr_user_id("ffffffff-ffff-ffff-ffff-ffffffffffff") is None
    assert len(requests_seen) == 4

    # Once cooldown passes, unknown user triggers a refresh again.
    clock.advance(60)
    assert client.resolve_seerr_user_id("ffffffff-ffff-ffff-ffff-ffffffffffff") is None
    assert len(requests_seen) == 6


def test_seerr_tv_details_and_request_status_codes() -> None:
    posted_bodies: list[dict[str, Any]] = []
    next_post_status = 201
    next_post_body: dict[str, Any] = {"id": 88, "status": MediaRequestStatus.APPROVED}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/tv/1396":
            return httpx.Response(
                200,
                json={
                    "id": 1396,
                    "name": "Breaking Bad",
                    "numberOfSeasons": 5,
                    "seasons": [
                        {
                            "id": 3572,
                            "seasonNumber": 1,
                            "episodeCount": 7,
                            "airDate": "2008-01-20",
                            "name": "Season 1",
                        },
                        {
                            "id": 3573,
                            "seasonNumber": 2,
                            "episodeCount": 13,
                            "airDate": "2009-03-08",
                            "name": "Season 2",
                        },
                    ],
                    "mediaInfo": {
                        "id": 10,
                        "tmdbId": 1396,
                        "status": MediaStatus.PARTIALLY_AVAILABLE,
                        "status4k": MediaStatus.UNKNOWN,
                        "seasons": [
                            {
                                "id": 1,
                                "seasonNumber": 1,
                                "status": MediaStatus.AVAILABLE,
                                "status4k": MediaStatus.UNKNOWN,
                            },
                            {
                                "id": 2,
                                "seasonNumber": 2,
                                "status": MediaStatus.UNKNOWN,
                                "status4k": MediaStatus.UNKNOWN,
                            },
                        ],
                        "requests": [
                            {
                                "id": 55,
                                "status": MediaRequestStatus.DECLINED,
                                "is4k": False,
                                "seasons": [
                                    {
                                        "id": 90,
                                        "seasonNumber": 2,
                                        "status": MediaRequestStatus.DECLINED,
                                    }
                                ],
                            }
                        ],
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/api/v1/request":
            posted_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(next_post_status, json=next_post_body)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = SeerrClient(
        "http://seerr:5055",
        "seerr-key",
        http_client=httpx.Client(
            base_url="http://seerr:5055",
            transport=httpx.MockTransport(handler),
        ),
    )

    tv = client.get_tv_details(1396)
    assert tv.name == "Breaking Bad"
    assert tv.number_of_seasons == 5
    assert tv.get_season(1).episode_count == 7  # type: ignore[union-attr]
    assert tv.media_info is not None
    assert tv.media_info.seasons[0].status == MediaStatus.AVAILABLE
    assert tv.media_info.requests[0].status == MediaRequestStatus.DECLINED

    payload = build_season_request_payload(
        tmdb_id=1396,
        season_number=2,
        is_4k=False,
        user_id=4,
        server_id=0,
        profile_id=6,
        root_folder="/tv",
    )
    assert payload == {
        "mediaType": "tv",
        "mediaId": 1396,
        "seasons": [2],
        "is4k": False,
        "userId": 4,
        "serverId": 0,
        "profileId": 6,
        "rootFolder": "/tv",
    }

    res_201 = client.create_season_request(payload)
    assert res_201.outcome == "created"
    assert res_201.request_id == 88
    assert posted_bodies[-1] == payload

    next_post_status = 202
    next_post_body = {"message": "No seasons available to request"}
    res_202 = client.create_season_request(payload)
    assert res_202.outcome == "already_available"

    next_post_status = 409
    next_post_body = {"message": "Request for this media already exists."}
    res_409 = client.create_season_request(payload)
    assert res_409.outcome == "duplicate"

    next_post_status = 403
    next_post_body = {"message": "Series Quota exceeded."}
    res_403 = client.create_season_request(payload)
    assert res_403.outcome == "forbidden"

    next_post_status = 500
    next_post_body = {"message": "Internal error"}
    with pytest.raises(SeerrError) as exc_500:
        client.create_season_request(payload)
    assert exc_500.value.status_code == 500


def test_seerr_get_season_air_date_and_episode_fallback() -> None:
    responses: dict[str, dict[str, Any]] = {
        "/api/v1/tv/1421/season/2": {
            "id": 200,
            "airDate": "2010-09-22",
            "episodes": [{"episodeNumber": 1, "airDate": "2010-09-22"}],
        },
        "/api/v1/tv/1421/season/3": {
            "id": 300,
            "airDate": "",
            "episodes": [
                {"episodeNumber": 2, "airDate": "2011-09-28"},
                {"episodeNumber": 1, "airDate": "2011-09-21"},
                {"episodeNumber": 3, "airDate": "not-a-date"},
            ],
        },
        "/api/v1/tv/1421/season/4": {
            "id": 400,
            "airDate": None,
            "episodes": [{"episodeNumber": 1, "airDate": None}],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=responses[request.url.path])

    client = SeerrClient(
        "http://seerr:5055",
        "seerr-key",
        http_client=httpx.Client(
            base_url="http://seerr:5055",
            transport=httpx.MockTransport(handler),
        ),
    )

    assert client.get_season_air_date(1421, 2) == "2010-09-22"
    assert client.get_season_air_date(1421, 3) == "2011-09-21"
    assert client.get_season_air_date(1421, 4) is None
