# seerr-prefetch

[![CI & Publish Docker Image](https://github.com/ciotorcristian/seerr-prefetch/actions/workflows/ci-publish.yml/badge.svg)](https://github.com/ciotorcristian/seerr-prefetch/actions/workflows/ci-publish.yml)
[![Container Image](https://img.shields.io/badge/ghcr.io-seerr--prefetch-blue?logo=docker)](https://github.com/ciotorcristian/seerr-prefetch/pkgs/container/seerr-prefetch)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Lightweight, stateless Docker service that watches active TV playback on **Jellyfin** and automatically requests the next season through **Seerr** (inspired by [`p-hueber/prefetcharr`](https://github.com/p-hueber/prefetcharr)).

## How It Works

1. Polls Jellyfin `GET /Sessions` every `POLL_INTERVAL` seconds for active `Episode` playback (ignoring movies, music, live TV, trailers, and Season 0 Specials).
2. Applies `INCLUDED_USERS` / `EXCLUDED_USERS` filters and the `MIN_WATCH_PERCENT` accidental-click guard.
3. Resolves the series TMDB ID via Jellyfin `GET /Items?ids={SeriesId}&fields=ProviderIds`.
4. Queries Seerr `GET /api/v1/tv/{tmdbId}` and calculates remaining episodes using **TMDB's authoritative `episodeCount`** and `max(IndexNumber, IndexNumberEnd)` (so incomplete local seasons do not trigger prematurely, and multi-episode files are handled accurately).
5. When `remaining <= REMAINING_EPISODES`, verifies that `current_season + 1` exists with `episodeCount > 0`, passes the air-date/lookahead guard, is not already available/pending/processing/blocklisted in the requested 4K/non-4K tier, and was not previously declined (unless `RETRY_DECLINED=true`).
6. Maps the Jellyfin `UserId` (with UUID dash normalization) to the Seerr user via paginated `GET /api/v1/user`, submits `POST /api/v1/request`, and caches the decision for `CACHE_TTL_SECONDS`.

---

## Prerequisites & API Keys

### Jellyfin API Key
1. Sign in to Jellyfin as an administrator.
2. Go to **Dashboard -> Advanced -> API Keys** and create a key named `seerr-prefetch`.
3. Copy it into `JELLYFIN_API_KEY`.

`seerr-prefetch` authenticates with `Authorization: MediaBrowser Token="<JELLYFIN_API_KEY>"`.

### Seerr API Key
1. Sign in to Seerr as an administrator.
2. Go to **Settings -> General -> API Key** and copy it into `SEERR_API_KEY`.
3. Ensure Jellyfin users who watch shows have signed into Seerr at least once (or been imported under **Users -> Import Jellyfin Users**) so their `jellyfinUserId` is linked. For unlinked users, configure `FALLBACK_SEERR_USER_ID` or `REQUIRE_LINKED_USER=false`.

`seerr-prefetch` authenticates with `X-Api-Key: <SEERR_API_KEY>` (admin scope, enabling `userId` attribution and optional `serverId`/`profileId`/`rootFolder` overrides).

---

## Deploying on Your Server

You do **not** need to clone the repo or build anything on your server — prebuilt `linux/amd64` images are published automatically to GitHub Container Registry (`ghcr.io/ciotorcristian/seerr-prefetch:latest`).

### Option 1: Docker Compose CLI + `.env` (Recommended)

1. Create a folder on your server and download `compose.yaml` and `.env.example`:
   ```bash
   mkdir -p /opt/seerr-prefetch && cd /opt/seerr-prefetch
   curl -fsSLO https://raw.githubusercontent.com/ciotorcristian/seerr-prefetch/main/compose.yaml
   curl -fsSL https://raw.githubusercontent.com/ciotorcristian/seerr-prefetch/main/.env.example -o .env
   chmod 600 .env
   ```
2. Edit `.env` with your Jellyfin and Seerr URLs and API keys (leave `DRY_RUN=true` for initial testing):
   ```bash
   nano .env
   ```
   - If Jellyfin and Seerr share an existing Docker network (e.g. `media`), uncomment the `networks:` blocks in `compose.yaml` and use container hostnames (`http://jellyfin:8096`, `http://seerr:5055`).
   - Otherwise, use their LAN IP or internal URLs (`http://192.168.1.50:8096`, `http://192.168.1.50:5055`).
3. Start the container and watch the logs:
   ```bash
   docker compose up -d
   docker compose logs -f seerr-prefetch
   ```
4. Verify:
   - Startup logs show `Connected to Jellyfin ...` and `Connected to Seerr ...`.
   - `docker compose ps` reports `(healthy)` after ~20–30 seconds.
   - Play an episode within `REMAINING_EPISODES` of a season finale (scrubbed past `MIN_WATCH_PERCENT`) and confirm you see `[DRY RUN] Would POST /api/v1/request ...` with the expected payload.
5. Enable live requests by setting `DRY_RUN=false` in `.env` and recreating the container:
   ```bash
   docker compose up -d
   ```

#### Updating Later
```bash
cd /opt/seerr-prefetch
docker compose pull && docker compose up -d
```

### Option 2: Portainer / Dockge (Single-File Stack)

If you manage stacks from a web UI without a separate `.env` file, paste this directly into a new stack:

```yaml
services:
  seerr-prefetch:
    image: ghcr.io/ciotorcristian/seerr-prefetch:latest
    container_name: seerr-prefetch
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /tmp:size=16m,noexec,nosuid,nodev
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    environment:
      JELLYFIN_URL: "http://jellyfin:8096"
      JELLYFIN_API_KEY: "replace-with-jellyfin-api-key"
      SEERR_URL: "http://seerr:5055"
      SEERR_API_KEY: "replace-with-seerr-api-key"
      DRY_RUN: "true" # Switch to "false" after verifying logs
      POLL_INTERVAL: "60"
      REMAINING_EPISODES: "2"
      MIN_WATCH_PERCENT: "10"
      ALLOW_UNAIRED_SEASONS: "false"
      UNAIRED_LOOKAHEAD_DAYS: "0"
      RETRY_DECLINED: "false"
      REQUIRE_LINKED_USER: "true"
      REQUEST_4K: "false"
      CACHE_TTL_SECONDS: "21600"
      LOG_LEVEL: "INFO"
```

---

## Container Security & Runtime Details

- Runs as non-root `UID 1000` (`seerr-prefetch`) with Python directly at PID 1 (no init wrappers).
- Fully stateless and compatible with `read_only: true` + `tmpfs: [/tmp]`, `cap_drop: [ALL]`, and `no-new-privileges:true`.
- Built-in Docker `HEALTHCHECK` verifies the poll loop heartbeat in `/tmp/seerr-prefetch-heartbeat`.
- API keys and webhook URLs are redacted from logs and tracebacks, and `httpx`/`httpcore` debug header logging is suppressed.

---

## Configuration Reference

| Variable | Required | Default | Description |
| --- | :---: | --- | --- |
| `JELLYFIN_URL` | Yes | — | Base URL of your Jellyfin server (e.g., `http://jellyfin:8096`). |
| `JELLYFIN_API_KEY` | Yes | — | Jellyfin admin API key. |
| `SEERR_URL` | Yes | — | Base URL of your Seerr instance (e.g., `http://seerr:5055`). |
| `SEERR_API_KEY` | Yes | — | Seerr API key (`X-Api-Key`). |
| `POLL_INTERVAL` | No | `60` | Seconds between Jellyfin `/Sessions` polls. |
| `REMAINING_EPISODES` | No | `2` | Trigger when `season_episode_count - current_episode <= REMAINING_EPISODES`. |
| `MIN_WATCH_PERCENT` | No | `10` | Minimum playback percentage (`0`–`100`) required before triggering. |
| `ALLOW_UNAIRED_SEASONS` | No | `false` | If `false`, skip seasons with TBA (`null`) or future `airDate`. |
| `UNAIRED_LOOKAHEAD_DAYS` | No | `0` | When `ALLOW_UNAIRED_SEASONS=false`, allow future seasons airing within `N` days. |
| `RETRY_DECLINED` | No | `false` | If `false`, skip seasons with a prior `DECLINED` request in Seerr. |
| `INCLUDED_USERS` | No | *(all)* | Comma-separated Jellyfin usernames (case-insensitive) or user IDs to include. |
| `EXCLUDED_USERS` | No | *(none)* | Comma-separated Jellyfin usernames or user IDs to exclude (overrides include). |
| `USER_CACHE_TTL` | No | `3600` | Seconds to cache the Jellyfin-to-Seerr user mapping. |
| `USER_CACHE_REFRESH_COOLDOWN` | No | `60` | Minimum seconds between on-demand user map refreshes on a cache miss. |
| `FALLBACK_SEERR_USER_ID` | No | *(unset)* | Seerr integer user ID to attribute requests when a Jellyfin user is unlinked. |
| `REQUIRE_LINKED_USER` | No | `true` | If `true` and no linked/fallback user exists, skip. If `false`, submit as API key default user. |
| `REQUEST_4K` | No | `false` | Request 4K tier (`is4k: true`) and evaluate 4K season status/requests. |
| `SEERR_SERVER_ID` | No | *(unset)* | Optional Sonarr server ID override (`>= 0`) passed in `POST /api/v1/request`. |
| `SEERR_PROFILE_ID` | No | *(unset)* | Optional quality profile ID override passed in `POST /api/v1/request`. |
| `SEERR_ROOT_FOLDER` | No | *(unset)* | Optional root folder path override passed in `POST /api/v1/request`. |
| `CACHE_TTL_SECONDS` | No | `21600` | In-memory decision cache TTL in seconds (default 6 hours). |
| `DRY_RUN` | No | `false` (`true` in `.env.example`) | Run all checks and log the exact request payload without calling `POST /api/v1/request`. |
| `HTTP_CONNECT_TIMEOUT` | No | `5` | HTTP connect timeout in seconds. |
| `HTTP_READ_TIMEOUT` | No | `15` | HTTP read timeout in seconds. |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. API keys are never logged. |
| `WEBHOOK_URL` | No | *(unset)* | Optional HTTP URL to receive a JSON `POST` when a new season request is created. |
| `HEARTBEAT_FILE` | No | `/tmp/seerr-prefetch-heartbeat` | Path where the poll-loop heartbeat timestamp is written for Docker `HEALTHCHECK`. |

---

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
ruff check src tests
ruff format --check src tests
pytest -v
```

To build the Docker image locally:

```bash
docker build -t seerr-prefetch:local .
```

## License

[MIT](LICENSE)
