"""Entrypoint, signal handling, startup probes, heartbeat writer, and poll loop."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from seerr_prefetch import __version__
from seerr_prefetch.config import Settings
from seerr_prefetch.engine import PrefetchEngine
from seerr_prefetch.jellyfin import JellyfinClient, JellyfinError
from seerr_prefetch.seerr import SeerrClient, SeerrError

logger = logging.getLogger("seerr-prefetch")


class RedactingFormatter(logging.Formatter):
    """Formatter that scrubs configured secrets from messages and tracebacks."""

    def __init__(
        self,
        fmt: str,
        datefmt: str | None = None,
        secrets: tuple[str, ...] = (),
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for secret in self._secrets:
            if secret in rendered:
                rendered = rendered.replace(secret, "[REDACTED]")
        return rendered


def configure_logging(level: str, secrets: tuple[str, ...] = ()) -> None:
    """Configure structured readable stdout logging with secret redaction."""
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, level, logging.INFO))

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        RedactingFormatter(
            fmt="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
            secrets=secrets,
        )
    )
    root.addHandler(handler)

    # Prevent httpx/httpcore DEBUG logs from printing Authorization or X-Api-Key headers.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def write_heartbeat(path: str | Path) -> None:
    """Atomically write current epoch timestamp to the heartbeat file (typically in /tmp)."""
    target = Path(path)
    tmp_target = target.with_suffix(".tmp")
    timestamp = f"{time.time():.3f}\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_target.write_text(timestamp, encoding="utf-8")
        os.replace(tmp_target, target)
    except OSError as exc:
        logger.warning("Failed to update heartbeat file %s: %s", target, exc)


def run_startup_checks(jellyfin: JellyfinClient, seerr: SeerrClient) -> None:
    """Probe Jellyfin and Seerr connectivity/auth without crashing if services are booting."""
    try:
        jf_info = jellyfin.check_connection()
        logger.info(
            "Connected to Jellyfin '%s' (version %s)",
            jf_info.server_name,
            jf_info.version,
        )
    except JellyfinError as exc:
        logger.warning(
            "Startup Jellyfin check failed (%s); will keep retrying on poll loop",
            exc,
        )

    try:
        seerr_auth = seerr.check_connection()
        logger.info(
            "Connected to Seerr (authenticated as '%s', userId=%d)",
            seerr_auth.display_name,
            seerr_auth.user_id,
        )
    except SeerrError as exc:
        logger.warning(
            "Startup Seerr check failed (%s); will keep retrying on poll loop",
            exc,
        )


def run_loop(
    settings: Settings,
    engine: PrefetchEngine,
    stop_event: threading.Event,
) -> None:
    """Foreground polling loop interrupted immediately by stop_event."""
    write_heartbeat(settings.heartbeat_file)

    while not stop_event.is_set():
        engine.poll_once()
        write_heartbeat(settings.heartbeat_file)

        # Wait up to poll_interval seconds, waking immediately on SIGTERM/SIGINT.
        if stop_event.wait(timeout=settings.poll_interval):
            break


def main() -> int:
    """Application entrypoint for PID 1 foreground container execution."""
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        # Format concise validation errors without exposing secret values.
        configure_logging("ERROR")
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ()))
            logger.error("Configuration error for %s: %s", loc, err.get("msg"))
        return 1

    configure_logging(settings.log_level, settings.secrets_to_redact())

    logger.info(
        "Starting seerr-prefetch %s (poll=%ds, remaining<=%d, minWatch=%.1f%%, 4k=%s, dryRun=%s)",
        __version__,
        settings.poll_interval,
        settings.remaining_episodes,
        settings.min_watch_percent,
        settings.request_4k,
        settings.dry_run,
    )

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s; shutting down gracefully...", sig_name)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    with (
        JellyfinClient(
            base_url=settings.jellyfin_url,
            api_key=settings.jellyfin_api_key.get_secret_value(),
            connect_timeout=settings.http_connect_timeout,
            read_timeout=settings.http_read_timeout,
        ) as jellyfin,
        SeerrClient(
            base_url=settings.seerr_url,
            api_key=settings.seerr_api_key.get_secret_value(),
            connect_timeout=settings.http_connect_timeout,
            read_timeout=settings.http_read_timeout,
            user_cache_ttl=settings.user_cache_ttl,
            user_cache_refresh_cooldown=settings.user_cache_refresh_cooldown,
        ) as seerr,
    ):
        engine = PrefetchEngine(settings=settings, jellyfin=jellyfin, seerr=seerr)
        try:
            run_startup_checks(jellyfin, seerr)
            run_loop(settings, engine, stop_event)
        finally:
            engine.close()

    logger.info("seerr-prefetch stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
