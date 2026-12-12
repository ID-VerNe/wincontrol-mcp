"""JSON-lines audit trail for mutating tools."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

from wincontrol_mcp.config import ACTIONS_LOG

_lock = threading.Lock()


def audit(tool: str, payload: dict) -> None:
    try:
        line = (
            json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "tool": tool,
                    **payload,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        with _lock, open(ACTIONS_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
