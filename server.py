"""Compatibility shim: keeps `python server.py` working after the src-layout move.

Prefer `python -m wincontrol_mcp.server`. The real implementation lives in
src/wincontrol_mcp/server.py.
"""

from __future__ import annotations

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wincontrol_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
