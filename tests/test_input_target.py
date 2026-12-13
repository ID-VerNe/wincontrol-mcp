"""Input tools must report where keys land and refuse blind sends."""

from __future__ import annotations

import json
import inspect

import pytest

from wincontrol_mcp import server
from wincontrol_mcp.win32.process import can_inject, current_integrity, process_integrity


def _two_windows():
    rows = [
        r for r in server.list_windows()
        if r["hwnd"] and can_inject(process_integrity(r["pid"]), current_integrity()) is not False
    ]
    if len(rows) < 2:
        pytest.skip("need at least two visible non-elevated windows")
    return rows[0], rows[1]


def test_input_tools_default_to_focus_true():
    for fn in (server.type_text, server.press_key):
        params = inspect.signature(fn).parameters
        assert params["focus"].default is True
        assert params["window"].default == ""
        assert params["hwnd"].default is None


def test_focus_failure_refuses_to_send(monkeypatch):
    a, _ = _two_windows()
    monkeypatch.setattr(server, "focus_only", lambda hwnd: False)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    sent: list = []
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))

    with pytest.raises(Exception, match="refusing to send"):
        server.press_key("f6", hwnd=a["hwnd"])
    assert sent == []


def test_unnamed_target_reports_foreground(monkeypatch):
    a, b = _two_windows()
    monkeypatch.setattr(server, "foreground_window", lambda: b["hwnd"])
    ctx = server._input_target(a["hwnd"], "", focus=False)
    assert ctx["target_hwnd"] == a["hwnd"]
    assert ctx["foreground_hwnd"] == b["hwnd"]
    assert "not foreground" in ctx["warning"]


def test_reply_warns_when_foreground_changes(monkeypatch):
    monkeypatch.setattr(server, "_foreground_info", lambda: (222, "elsewhere"))
    ctx = {"target_hwnd": None, "target_title": None,
           "foreground_hwnd": 111, "foreground_title": "start"}
    payload = json.loads(server._input_result(ctx, {"ok": True}))
    assert payload["foreground_after_hwnd"] == 222
    assert "changed during injection" in payload["warning"]
