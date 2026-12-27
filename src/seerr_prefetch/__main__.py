"""Allow running the service via `python -m seerr_prefetch`."""

import sys

from seerr_prefetch.main import main

if __name__ == "__main__":
    sys.exit(main())
