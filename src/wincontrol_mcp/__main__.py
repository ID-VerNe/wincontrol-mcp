"""Allow ``python -m wincontrol_mcp`` to act as the CLI."""

from __future__ import annotations

import sys

from wincontrol_mcp.cli import main

if __name__ == "__main__":
    sys.exit(main())
