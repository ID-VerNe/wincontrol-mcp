"""Clipboard encoding/retry and wait-loop tests (no UI needed)."""

from __future__ import annotations

import time

import pytest

from wincontrol_mcp import wait
from wincontrol_mcp.win32 import clipboard


def test_utf16_payload_is_nul_terminated():
    assert clipboard._utf16_payload("a") == b"a\x00\x00\x00"
    assert clipboard._utf16_payload("中") == "中".encode("utf-16-le") + b"\x00\x00"


def test_clipboard_busy_retries_three_times(monkeypatch):
    attempts = []

    def closed(_hwnd):
        attempts.append(1)
        return 0

    monkeypatch.setattr(clipboard.user32, "OpenClipboard", closed)
    monkeypatch.setattr(clipboard.time, "sleep", lambda seconds: None)
    with pytest.raises(clipboard.ClipboardBusy, match="failed 3 times"):
        clipboard.get_text()
    assert len(attempts) == 3


def test_poll_until_returns_first_truthy():
    calls = []

    def probe():
        calls.append(1)
        return "ready" if len(calls) == 2 else None

    value, elapsed, timed_out = wait.poll_until(probe, timeout=1, interval=0.02)
    assert value == "ready"
    assert timed_out is False
    assert len(calls) == 2
    assert elapsed < 0.5


def test_poll_until_times_out_with_last_value():
    started = time.monotonic()
    value, elapsed, timed_out = wait.poll_until(lambda: None, timeout=0.15, interval=0.02)
    assert value is None
    assert timed_out is True
    assert elapsed >= 0.1
    assert time.monotonic() - started < 1.0


def test_poll_until_swallows_probe_errors():
    state = {"n": 0}

    def probe():
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("window vanished")
        return "back"

    value, _elapsed, timed_out = wait.poll_until(probe, timeout=1, interval=0.02)
    assert value == "back"
    assert timed_out is False


def test_wait_title_change_foreground_skips_empty_and_other_apps(monkeypatch):
    from wincontrol_mcp import server

    frames = iter([100, 100, 200, 200, 200])
    titles = {100: "one", 200: "two"}
    pids = {100: 7, 200: 7, 300: 8}

    monkeypatch.setattr(server, "foreground_window", lambda: next(frames))
    monkeypatch.setattr(server, "window_title", lambda hwnd: titles.get(hwnd, ""))
    monkeypatch.setattr(server, "window_pid", lambda hwnd: pids[hwnd])

    result = server.wait_title_change(foreground=True, timeout=1, interval=0.02)
    parsed = __import__("json").loads(result)
    assert parsed["after"] == "two"
    assert parsed["foreground"] is True


def test_wait_title_change_foreground_honors_pid(monkeypatch):
    from wincontrol_mcp import server

    frames = iter([100, 300, 300, 200, 200])
    titles = {100: "one", 200: "two", 300: "other"}
    pids = {100: 7, 200: 7, 300: 8}

    monkeypatch.setattr(server, "foreground_window", lambda: next(frames))
    monkeypatch.setattr(server, "window_title", lambda hwnd: titles.get(hwnd, ""))
    monkeypatch.setattr(server, "window_pid", lambda hwnd: pids[hwnd])

    change = server.wait_title_change(foreground=True, timeout=1, interval=0.02)
    assert __import__("json").loads(change)["hwnd"] == 200
