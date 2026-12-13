"""Chromium tab discovery/activation tests."""

from __future__ import annotations

import pytest

from wincontrol_mcp.win32 import chrome


def _rows():
    return [
        {"hwnd": 11, "title": "A - Google Chrome", "pid": 10,
         "class": "Chrome_WidgetWin_1", "state": "maximized"},
        {"hwnd": 12, "title": "B - Google Chrome", "pid": 10,
         "class": "Chrome_WidgetWin_1", "state": "minimized"},
    ]


@pytest.fixture
def chromium(monkeypatch):
    monkeypatch.setattr(chrome, "window_pid", lambda hwnd: 10)
    monkeypatch.setattr(chrome, "window_class", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(chrome, "process_image_path", lambda pid: r"C:\Chrome\chrome.exe")
    monkeypatch.setattr(chrome, "list_windows", lambda **kwargs: _rows())
    monkeypatch.setattr(chrome, "foreground_window", lambda: 11)
    monkeypatch.setattr(chrome, "is_visible", lambda hwnd: True)
    monkeypatch.setattr(chrome, "_uia_titles", lambda hwnd: [])
    return chrome


def test_tab_list_marks_active_and_cleans_titles(chromium):
    data = chromium.tab_list(11)
    assert data["browser"] == "chrome.exe"
    assert [t["title"] for t in data["tabs"]] == ["A", "B"]
    assert [t["active"] for t in data["tabs"]] == [True, False]


def test_tab_index_is_stable_when_z_order_flips(chromium, monkeypatch):
    flipped = [
        {"hwnd": 12, "title": "B - Google Chrome", "pid": 10,
         "class": "Chrome_WidgetWin_1", "state": "minimized"},
        {"hwnd": 11, "title": "A - Google Chrome", "pid": 10,
         "class": "Chrome_WidgetWin_1", "state": "maximized"},
    ]
    monkeypatch.setattr(chromium, "list_windows", lambda **kwargs: flipped)
    data = chromium.tab_list(11)
    assert [(t["index"], t["hwnd"]) for t in data["tabs"]] == [(0, 11), (1, 12)]


def test_tab_list_uses_uia_order_when_it_maps(chromium, monkeypatch):
    monkeypatch.setattr(chromium, "_uia_titles", lambda hwnd: ["B", "A"])
    data = chromium.tab_list(11)
    assert [t["title"] for t in data["tabs"]] == ["B", "A"]
    assert data["tabs"][0]["hwnd"] == 12


def test_tab_activate_index_and_title(chromium, monkeypatch):
    calls = []
    monkeypatch.setattr(
        chromium, "tab_list",
        lambda hwnd: {"tabs": [
            {"index": 0, "title": "A", "active": True, "hwnd": 11},
            {"index": 1, "title": "B", "active": False, "hwnd": 12},
        ]},
    )
    monkeypatch.setattr(chromium, "show_window", lambda hwnd, restore=False: calls.append((hwnd, restore)))
    monkeypatch.setattr(chromium, "focus_only", lambda hwnd: calls.append((hwnd, "focus")) or True)

    by_index = chromium.tab_activate(11, index=1)
    assert by_index["hwnd"] == 12
    assert by_index["activated"] is True

    by_title = chromium.tab_activate(11, tab_title="A")
    assert by_title["hwnd"] == 11
    assert calls == [(12, True), (12, "focus"), (11, True), (11, "focus")]


def test_tab_activate_rejects_unknown_title(chromium):
    with pytest.raises(ValueError, match="not found"):
        chromium.tab_activate(11, tab_title="missing")


def test_non_chromium_is_rejected(chromium, monkeypatch):
    monkeypatch.setattr(chromium, "window_class", lambda hwnd: "Notepad")
    monkeypatch.setattr(chromium, "process_image_path", lambda pid: r"C:\Windows\notepad.exe")
    with pytest.raises(ValueError, match="not a Chromium"):
        chromium.tab_list(11)


def test_clean_title():
    assert chrome.clean_title("DASH - Google Chrome") == "DASH"
    assert chrome.clean_title("DASH - Microsoft Edge") == "DASH"
    assert chrome.clean_title("plain") == "plain"
