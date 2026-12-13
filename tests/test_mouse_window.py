"""Mouse-button/modifier and window lifecycle tests (no real input injected)."""

from __future__ import annotations

import json

import pytest

from wincontrol_mcp import server
from wincontrol_mcp.win32 import window as win32_window


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(server, "_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)


def test_click_modifiers_count_and_interval(monkeypatch):
    sent = []
    mouse = []
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))
    monkeypatch.setattr(server, "_mouse_event", lambda flag, data=0: mouse.append(flag))
    monkeypatch.setattr(server, "_check_bounds", lambda x, y: None)
    monkeypatch.setattr(server.user32, "SetCursorPos", lambda x, y: True)

    reply = server.click(10, 10, modifiers=["ctrl"], count=3, interval=0.2)
    assert "x3" in reply and "ctrl" in reply
    assert mouse == [
        server.MOUSEEVENTF_LEFTDOWN, server.MOUSEEVENTF_LEFTUP,
        server.MOUSEEVENTF_LEFTDOWN, server.MOUSEEVENTF_LEFTUP,
        server.MOUSEEVENTF_LEFTDOWN, server.MOUSEEVENTF_LEFTUP,
    ]
    assert len(sent) == 2  # ctrl down and ctrl up


def test_click_rejects_non_modifier(monkeypatch):
    monkeypatch.setattr(server, "_check_bounds", lambda x, y: None)
    with pytest.raises(Exception, match="modifier must be"):
        server.click(10, 10, modifiers=["enter"])


def test_mouse_down_up_emit_button_flags(monkeypatch):
    mouse = []
    monkeypatch.setattr(server, "_mouse_event", lambda flag, data=0: mouse.append(flag))
    monkeypatch.setattr(server, "input_cursor_pos", lambda: (5, 6))

    assert "down" in server.mouse_down("right")
    assert "up" in server.mouse_up("right")
    assert mouse == [server.MOUSEEVENTF_RIGHTDOWN, server.MOUSEEVENTF_RIGHTUP]


def test_move_to_monitor_clamps_size_to_work_area(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (100, "win"))
    monkeypatch.setattr(
        server, "monitors",
        lambda: [{"index": 0, "device": "DISPLAY1", "work_area": [0, 0, 800, 600]}],
    )
    monkeypatch.setattr(server, "is_maximized", lambda hwnd: False)
    monkeypatch.setattr(server, "is_minimized", lambda hwnd: False)
    monkeypatch.setattr(server, "window_rect", lambda hwnd: (-1000, 100, 200, 1000))
    monkeypatch.setattr(
        server, "window_set_rect",
        lambda hwnd, x, y, w, h: calls.append((hwnd, x, y, w, h)) or True,
    )

    payload = json.loads(server.move_to_monitor(hwnd=100, index=0))
    assert payload["ok"] is True
    assert calls == [(100, 0, 0, 800, 600)]
    assert payload["rect"] == [-1000, 100, 200, 1000]  # test stub's read-back


def test_set_window_state_and_minimize(monkeypatch):
    applied = []
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (100, "win"))
    monkeypatch.setattr(server, "window_set_state", lambda hwnd, state: applied.append(state))
    monkeypatch.setattr(server, "window_state", lambda hwnd: "minimized")
    monkeypatch.setattr(server, "window_rect", lambda hwnd: [10, 20, 300, 200])

    assert "minimized" in server.minimize_window(hwnd=100)
    assert applied == ["minimized"]

    applied.clear()
    monkeypatch.setattr(server, "window_state", lambda hwnd: "normal")
    payload = json.loads(server.set_window_state(hwnd=100, state="normal"))
    assert payload["ok"] is True
    assert applied == ["normal"]


def test_set_window_state_normal_uses_shownormal(monkeypatch):
    flags = []
    monkeypatch.setattr(win32_window.user32, "ShowWindow", lambda hwnd, flag: flags.append(flag))
    win32_window.set_window_state(1, "normal")
    win32_window.set_window_state(1, "minimized")
    win32_window.set_window_state(1, "maximized")
    assert flags == [
        win32_window.SW_SHOWNORMAL, win32_window.SW_MINIMIZE, win32_window.SW_MAXIMIZE,
    ]


def test_close_window_refuses_explorer(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (100, "win"))
    monkeypatch.setattr(server.user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 123)
    monkeypatch.setattr(server, "process_image_path", lambda pid: r"C:\Windows\explorer.exe")

    with pytest.raises(Exception, match="refusing to close system process"):
        server.close_window(hwnd=100)


def test_close_window_refuses_unverifiable_owner(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (100, "win"))
    monkeypatch.setattr(server.user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 123)
    monkeypatch.setattr(server, "process_image_path", lambda pid: "")

    with pytest.raises(Exception, match="cannot verify owner"):
        server.close_window(hwnd=100)
