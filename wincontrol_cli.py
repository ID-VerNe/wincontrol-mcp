"""Compatibility shim: keeps `python wincontrol_cli.py ...` working.

Prefer `python -m wincontrol_mcp ...`. The real implementation lives in
src/wincontrol_mcp/cli.py.
"""

from __future__ import annotations

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wincontrol_mcp.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
