"""Compatibility shim: keeps `python dexter_driver.py ...` working.

Prefer src/wincontrol_mcp/dexter/driver.py (the MCP server points there by
default). Run it with the dexter/server venv interpreter.
"""

from __future__ import annotations

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wincontrol_mcp.dexter.driver import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
