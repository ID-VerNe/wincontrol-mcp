"""Paths and runtime directories.

Runtime artifacts (logs, pid file, screenshots) live under ``var/`` in the
checkout instead of next to the code. Override with ``WINCONTROL_DATA_DIR``;
an installed (read-only site-packages) copy falls back to ``%LOCALAPPDATA%``.
"""

from __future__ import annotations

import os

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(PACKAGE_DIR))


def _default_data_dir() -> str:
    override = os.environ.get("WINCONTROL_DATA_DIR")
    if override:
        return os.path.abspath(override)
    candidate = os.path.join(REPO_ROOT, "var")
    try:
        os.makedirs(candidate, exist_ok=True)
        probe = os.path.join(candidate, ".write-test")
        with open(probe, "w", encoding="ascii"):
            pass
        os.remove(probe)
        return candidate
    except OSError:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "wincontrol-mcp")


DATA_DIR = _default_data_dir()
ACTIONS_LOG = os.path.join(DATA_DIR, "actions.log")
SERVER_STDERR_LOG = os.path.join(DATA_DIR, "server_stderr.log")
SELFTEST_IMAGE = os.path.join(DATA_DIR, "selftest.png")
# Screenshots and UIA snapshots captured when an `expect` assertion fails.
EVIDENCE_DIR = os.path.join(DATA_DIR, "evidence")
