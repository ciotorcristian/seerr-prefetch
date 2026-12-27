"""Unit tests for main loop, startup checks, log secret redaction, and healthcheck."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx

from seerr_prefetch.config import Settings
from seerr_prefetch.healthcheck import is_healthy
from seerr_prefetch.jellyfin import JellyfinClient
from seerr_prefetch.main import RedactingFormatter, run_loop, run_startup_checks, write_heartbeat
from seerr_prefetch.seerr import SeerrClient


def test_redacting_formatter_scrubs_secrets_in_messages_and_tracebacks() -> None:
    formatter = RedactingFormatter(
        fmt="%(levelname)s %(message)s",
        secrets=("jf-super-secret", "seerr-super-secret"),
    )
    try:
        raise RuntimeError("boom with jf-super-secret and seerr-super-secret")
    except RuntimeError:
        record = logging.LogRecord(
            name="seerr-prefetch",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Request failed with token %s",
            args=("jf-super-secret",),
            exc_info=True,  # type: ignore[arg-type]
        )
        import sys

        record.exc_info = sys.exc_info()
        rendered = formatter.format(record)

    assert "jf-super-secret" not in rendered
    assert "seerr-super-secret" not in rendered
    assert "[REDACTED]" in rendered


def test_startup_checks_do_not_crash_when_services_unreachable() -> None:
    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    jf = JellyfinClient(
        "http://jellyfin:8096",
        "key",
        http_client=httpx.Client(
            base_url="http://jellyfin:8096",
            transport=httpx.MockTransport(fail_handler),
        ),
    )
    seerr = SeerrClient(
        "http://seerr:5055",
        "key",
        http_client=httpx.Client(
            base_url="http://seerr:5055",
            transport=httpx.MockTransport(fail_handler),
        ),
    )

    # Should log warnings and return cleanly without raising.
    run_startup_checks(jf, seerr)


def test_run_loop_interrupts_immediately_on_stop_event_and_writes_heartbeat(
    tmp_path: Path,
) -> None:
    heartbeat_path = tmp_path / "heartbeat"
    settings = Settings.model_validate(
        {
            "JELLYFIN_URL": "http://jellyfin:8096",
            "JELLYFIN_API_KEY": "jf-key",
            "SEERR_URL": "http://seerr:5055",
            "SEERR_API_KEY": "seerr-key",
            "POLL_INTERVAL": 3600,
            "HEARTBEAT_FILE": str(heartbeat_path),
        }
    )

    stop_event = threading.Event()
    engine = MagicMock()

    def stop_on_first_poll() -> list[object]:
        stop_event.set()
        return []

    engine.poll_once.side_effect = stop_on_first_poll

    started = time.monotonic()
    run_loop(settings, engine, stop_event)
    elapsed = time.monotonic() - started

    assert engine.poll_once.call_count == 1
    assert elapsed < 1.0
    assert is_healthy(heartbeat_path=heartbeat_path, poll_interval=60) is True


def test_healthcheck_fresh_stale_and_missing(tmp_path: Path) -> None:
    hb = tmp_path / "hb"
    assert is_healthy(heartbeat_path=hb, poll_interval=60, now=1000.0) is False

    hb.write_text("950.0\n", encoding="utf-8")
    assert is_healthy(heartbeat_path=hb, poll_interval=60, now=1000.0) is True

    # poll_interval=60 -> max_age = max(60*2 + 60, 180) = 180s.
    assert is_healthy(heartbeat_path=hb, poll_interval=60, now=1130.0) is True
    assert is_healthy(heartbeat_path=hb, poll_interval=60, now=1131.0) is False

    # Longer poll interval scales allowed heartbeat window.
    assert is_healthy(heartbeat_path=hb, poll_interval=300, now=1600.0) is True
    assert is_healthy(heartbeat_path=hb, poll_interval=300, now=1611.0) is False

    # Invalid file content fails closed.
    hb.write_text("not-a-timestamp\n", encoding="utf-8")
    assert is_healthy(heartbeat_path=hb, poll_interval=60, now=1000.0) is False

    # write_heartbeat creates a healthy file.
    write_heartbeat(hb)
    assert is_healthy(heartbeat_path=hb, poll_interval=60) is True
