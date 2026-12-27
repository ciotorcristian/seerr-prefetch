"""Docker HEALTHCHECK probe that verifies the poll loop heartbeat is fresh."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

DEFAULT_HEARTBEAT_FILE = "/tmp/seerr-prefetch-heartbeat"


def is_healthy(
    heartbeat_path: str | Path | None = None,
    poll_interval: int | None = None,
    now: float | None = None,
) -> bool:
    """Return True if the heartbeat file exists and its timestamp is within the allowed window."""
    path = Path(heartbeat_path or os.environ.get("HEARTBEAT_FILE") or DEFAULT_HEARTBEAT_FILE)
    if poll_interval is None:
        try:
            poll_interval = max(1, int(os.environ.get("POLL_INTERVAL", "60")))
        except ValueError:
            poll_interval = 60

    max_age = max(poll_interval * 2 + 60, 180)
    current_time = time.time() if now is None else now

    try:
        raw = path.read_text(encoding="utf-8").strip()
        heartbeat_ts = float(raw)
    except (OSError, ValueError):
        return False

    return (current_time - heartbeat_ts) <= max_age


def main() -> int:
    return 0 if is_healthy() else 1


if __name__ == "__main__":
    sys.exit(main())
