"""JSON-lines audit trail for mutating tools."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "actions.log")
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
        with _lock, open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
