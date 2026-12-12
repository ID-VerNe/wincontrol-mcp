"""JSON-lines audit trail for mutating tools.

Text typed through ``type_text`` is masked by default so passwords, 2FA codes
and private messages never land in ``actions.log`` in clear text. Set
``WINCONTROL_AUDIT_TEXT=full`` to log the original text.

The file rotates at ``WINCONTROL_AUDIT_MAX_MB`` (default 5 MB) and keeps three
backups (``actions.log.1`` … ``actions.log.3``), so a long-running tray session
cannot grow the log without bound.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

from wincontrol_mcp.config import ACTIONS_LOG

_lock = threading.Lock()

_DEFAULT_MAX_MB = 5.0
_BACKUPS = 3


def _max_bytes() -> int:
    raw = os.environ.get("WINCONTROL_AUDIT_MAX_MB")
    try:
        mb = float(raw) if raw else _DEFAULT_MAX_MB
    except ValueError:
        mb = _DEFAULT_MAX_MB
    if mb <= 0:
        mb = _DEFAULT_MAX_MB
    return int(mb * 1024 * 1024)


def _rotate_locked() -> None:
    """Rotate actions.log past the size cap. Never raises."""
    try:
        if os.path.getsize(ACTIONS_LOG) < _max_bytes():
            return
        for i in range(_BACKUPS - 1, 0, -1):
            src = f"{ACTIONS_LOG}.{i}"
            if os.path.exists(src):
                os.replace(src, f"{ACTIONS_LOG}.{i + 1}")
        os.replace(ACTIONS_LOG, f"{ACTIONS_LOG}.1")
    except OSError:
        pass


def text_payload(text: str) -> dict:
    """Audit payload for typed text: masked unless WINCONTROL_AUDIT_TEXT=full."""
    if os.environ.get("WINCONTROL_AUDIT_TEXT", "").strip().lower() == "full":
        return {"text": text, "len": len(text), "redacted": False}
    if len(text) <= 2:
        preview = "*" * len(text)
    else:
        preview = f"{text[0]}***{text[-1]}"
    return {"len": len(text), "preview": preview, "redacted": True}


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
        with _lock:
            _rotate_locked()
            with open(ACTIONS_LOG, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass
