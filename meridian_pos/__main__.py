"""Module runner for `python3 -m meridian_pos`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
