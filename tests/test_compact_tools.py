"""Compact public tool surface: every action routes to the right implementation."""

from __future__ import annotations

import json

import pytest

from wincontrol_mcp import server


def test_public_tool_surface_is_compact():
    names = [t.name for t in server.server._tool_manager.list_tools()]
    assert names == [
        "screenshot", "image_diff", "type_text", "system_info", "background",
        "mouse", "keys", "clipboard", "ui", "window", "wait", "expect", "dexter_act",
    ]


def test_screenshot_window_source_routes_to_printwindow(monkeypatch):
    calls = []
    monkeypatch.setattr(
        server, "window_image",
        lambda **kwargs: calls.append(kwargs) or ["image"],
    )
    assert server.screenshot(source="window", window="win", max_side=800) == ["image"]
    assert calls == [{"title": "win", "hwnd": None, "max_side": 800, "fmt": "png",
                      "quality": 90}]
    with pytest.raises(Exception, match="requires window"):
        server.screenshot(source="window")


def test_mouse_routes_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "click", lambda *a, **k: calls.append(("click", a, k)) or "ok")
    monkeypatch.setattr(server, "move", lambda *a, **k: calls.append(("move", a, k)) or "ok")
    monkeypatch.setattr(server, "drag", lambda *a, **k: calls.append(("drag", a, k)) or "ok")
    monkeypatch.setattr(server, "mouse_down", lambda *a, **k: calls.append(("down", a, k)) or "ok")
    monkeypatch.setattr(server, "mouse_up", lambda *a, **k: calls.append(("up", a, k)) or "ok")
    monkeypatch.setattr(server, "scroll", lambda *a, **k: calls.append(("scroll", a, k)) or "ok")

    server.mouse("click", x=1, y=2, count=2, modifiers=["ctrl"])
    server.mouse("move", x=3, y=4)
    server.mouse("drag", x=1, y=2, end_x=3, end_y=4)
    server.mouse("down", button="right")
    server.mouse("up", button="right")
    server.mouse("scroll", x=1, y=2, amount=-3)
    assert [c[0] for c in calls] == ["click", "move", "drag", "down", "up", "scroll"]
    assert calls[0][2]["count"] == 2


def test_keys_routes_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "press_key", lambda *a, **k: calls.append(("press", a, k)) or "ok")
    monkeypatch.setattr(server, "send_keys", lambda *a, **k: calls.append(("send", a, k)) or "ok")
    monkeypatch.setattr(server, "hold", lambda *a, **k: calls.append(("hold", a, k)) or "ok")
    monkeypatch.setattr(server, "release", lambda *a, **k: calls.append(("release", a, k)) or "ok")
    monkeypatch.setattr(server, "repeat", lambda *a, **k: calls.append(("repeat", a, k)) or "ok")

    server.keys("press", "ctrl+c")
    server.keys("send", ["f6", "text:a+b"])
    server.keys("hold", "shift")
    server.keys("release", "shift")
    server.keys("repeat", "tab", n=3)
    assert [c[0] for c in calls] == ["press", "send", "hold", "release", "repeat"]
    assert calls[1][1][0] == ["f6", "text:a+b"]
    assert calls[4][2]["n"] == 3


def test_background_routes_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "bg_click", lambda *a, **k: calls.append(("click", a, k)) or "ok")
    monkeypatch.setattr(server, "bg_menu", lambda *a, **k: calls.append(("menu", a, k)) or "ok")
    monkeypatch.setattr(server, "bg_scroll", lambda *a, **k: calls.append(("scroll", a, k)) or "ok")

    server.background("click", title="w", x=1, y=2)
    server.background("menu", title="w", path="文件,保存")
    server.background("scroll", title="w", amount=-2)
    assert [c[0] for c in calls] == ["click", "menu", "scroll"]


def test_ui_routes_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "ui_tree", lambda **k: calls.append(("tree", k)) or "ok")
    monkeypatch.setattr(server, "find_element", lambda **k: calls.append(("find", k)) or "ok")
    monkeypatch.setattr(server, "click_element", lambda **k: calls.append(("click", k)) or "ok")

    server.ui("tree", hwnd=1)
    server.ui("find", hwnd=1, name="OK")
    server.ui("click", hwnd=1, name="OK")
    assert [c[0] for c in calls] == ["tree", "find", "click"]
    assert calls[0][1]["max_nodes"] == 400
    assert calls[1][1]["max_nodes"] == 2000


def test_window_routes_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "window_list", lambda **k: calls.append(("list", k)) or "ok")
    monkeypatch.setattr(server, "focus_window", lambda *a, **k: calls.append(("focus", a, k)) or "ok")
    monkeypatch.setattr(server, "set_window_rect", lambda *a, **k: calls.append(("rect", a, k)) or "ok")
    monkeypatch.setattr(server, "set_window_state", lambda *a, **k: calls.append(("state", a, k)) or "ok")
    monkeypatch.setattr(server, "close_window", lambda *a, **k: calls.append(("close", a, k)) or "ok")
    monkeypatch.setattr(server, "move_to_monitor", lambda *a, **k: calls.append(("move", a, k)) or "ok")
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (1, "Chrome"))
    monkeypatch.setattr(
        server, "chrome_tab_list",
        lambda hwnd: {"browser_hwnd": hwnd, "tabs": [{"index": 0, "title": "A"}]},
    )
    monkeypatch.setattr(
        server, "chrome_tab_activate",
        lambda hwnd, index=None, tab_title="": {
            "activated": True, "hwnd": hwnd, "index": index or 0,
            "title": tab_title or "A", "foreground": True,
        },
    )

    server.window("list")
    server.window("focus", hwnd=1, restore=True)
    server.window("rect", hwnd=1, x=1, y=2, width=3, height=4)
    server.window("state", hwnd=1, state="maximized")
    server.window("close", hwnd=1, force=True)
    server.window("to_monitor", hwnd=1, index=2)
    tabs = json.loads(server.window("tabs", hwnd=1))
    active = json.loads(server.window("activate_tab", hwnd=1, tab_title="A"))
    assert tabs["tabs"][0]["title"] == "A"
    assert active["title"] == "A"
    assert [c[0] for c in calls] == ["list", "focus", "rect", "state", "close", "move"]


def test_wait_and_clipboard_route(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "wait_window", lambda *a, **k: calls.append(("open", a, k)) or "ok")
    monkeypatch.setattr(server, "wait_window_closed", lambda *a, **k: calls.append(("closed", a, k)) or "ok")
    monkeypatch.setattr(server, "wait_title_change", lambda **k: calls.append(("title", k)) or "ok")
    monkeypatch.setattr(server, "clipboard_get", lambda: calls.append(("get",)) or "text")
    monkeypatch.setattr(server, "clipboard_set", lambda text: calls.append(("set", text)) or "ok")

    server.wait("open", title="w")
    server.wait("closed", title="w")
    server.wait("title", title="w", foreground=True)
    assert server.clipboard("get") == "text"
    assert server.clipboard("set", "hi") == "ok"
    assert [c[0] for c in calls] == ["open", "closed", "title", "get", "set"]
