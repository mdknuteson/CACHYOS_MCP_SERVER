"""Allow launching the mainframe via `python -m muthur`."""

import sys

from muthur.server import main

if __name__ == "__main__":
    sys.exit(main())
