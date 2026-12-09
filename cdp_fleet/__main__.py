"""``python -m cdp_fleet`` — same as the ``cdp-fleet`` console script."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
