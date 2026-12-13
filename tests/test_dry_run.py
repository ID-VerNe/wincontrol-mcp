"""WINCONTROL_DRY_RUN: mutations are audited and reported, never executed."""

from __future__ import annotations

import json

import pytest

from wincontrol_mcp import server


CTX = {
    "target_hwnd": 1,
    "target_title": "test",
    "foreground_hwnd": 1,
    "foreground_title": "test",
}


@pytest.fixture
def dry(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    audits = []
    monkeypatch.setattr(server, "_audit", lambda action, detail=None: audits.append((action, detail)))
    monkeypatch.setattr(
        server, "_input_target",
        lambda hwnd, title, focus, dry_run=False: dict(CTX),
    )
    return audits


def _boom(*args, **kwargs):
    raise AssertionError("real input must not run in dry-run")


def test_dry_run_flag_parsing(monkeypatch):
    for value in ("1", "true", "YES", "on", " true "):
        monkeypatch.setenv("WINCONTROL_DRY_RUN", value)
        assert server._dry_run_enabled() is True
    for value in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("WINCONTROL_DRY_RUN", value)
        assert server._dry_run_enabled() is False


def test_disabling_dry_run_restores_real_input(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "0")
    sent = []
    monkeypatch.setattr(server, "_input_target", lambda hwnd, title, focus: dict(CTX))
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))
    monkeypatch.setattr(server, "_audit", lambda *args, **kwargs: None)

    result = json.loads(server.press_key("ctrl+a"))

    assert result["ok"] is True
    assert "dry_run" not in result
    assert len(sent) == 1


def test_type_text_does_not_type_or_press_enter(dry, monkeypatch):
    monkeypatch.setattr(server, "input_type_text", _boom)
    monkeypatch.setattr(server, "input_press_enter", _boom)

    result = json.loads(server.type_text("hello", enter=True))

    assert result["dry_run"] is True
    assert result["chars"] == 5
    assert result["enter"] is True
    assert "warning" not in result
    assert dry[-1][0] == "type_text"
    assert dry[-1][1]["dry_run"] is True


def test_press_key_and_drag_do_not_touch_the_os(dry, monkeypatch):
    monkeypatch.setattr(server, "_send", _boom)
    monkeypatch.setattr(server, "_mouse_event", _boom)

    keyed = json.loads(server.press_key("ctrl+a"))
    assert keyed["dry_run"] is True
    assert keyed["keys"] == "ctrl+a"

    dragged = json.loads(server.drag(10, 20, 30, 40))
    assert dragged["dry_run"] is True
    assert dragged["from"] == [10, 20]
    assert dragged["to"] == [30, 40]


def test_mouse_click_reports_without_clicking(dry, monkeypatch):
    monkeypatch.setattr(server, "_mouse_event", _boom)

    result = json.loads(server.mouse("click", x=12, y=34, count=2))

    assert result["dry_run"] is True
    assert result["action"] == "click"
    assert result["x"] == 12 and result["y"] == 34
    assert result["count"] == 2


def test_send_keys_dry_run_reports_bad_step_without_raising(dry, monkeypatch):
    monkeypatch.setattr(server, "_send", _boom)
    monkeypatch.setattr(server, "input_type_text", _boom)

    result = json.loads(server.send_keys(["ctrl+a", "ctrl+notakey", "enter"]))

    assert result["ok"] is False
    assert result["dry_run"] is True
    assert result["step"] == 2
    assert result["key"] == "ctrl+notakey"
    assert result["executed"] == 1
    assert "unknown key" in result["error"]


def test_clipboard_set_does_not_replace_clipboard(dry, monkeypatch):
    monkeypatch.setattr(server.clipboard_mod, "set_text", _boom)

    result = json.loads(server.clipboard("set", text="do not write"))

    assert result["dry_run"] is True
    assert result["action"] == "clipboard_set"
    assert result["chars"] == len("do not write")


def test_window_focus_and_state_do_not_change_windows(dry, monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (7, "Notepad"))
    monkeypatch.setattr(server, "show_window", _boom)
    monkeypatch.setattr(server, "window_set_state", _boom)

    focused = json.loads(server.window("focus", hwnd=7, restore=True))
    assert focused["dry_run"] is True
    assert focused["action"] == "focus_window"
    assert focused["hwnd"] == 7
    assert focused["restore"] is True

    stated = json.loads(server.window("state", hwnd=7, state="maximized"))
    assert stated["dry_run"] is True
    assert stated["action"] == "set_window_state"
    assert stated["requested"] == "maximized"


def test_window_close_does_not_post_or_terminate(dry, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (7, "Notepad"))
    monkeypatch.setattr(server, "user32", SimpleNamespace(IsWindow=lambda hwnd: True))
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 1234)
    monkeypatch.setattr(server, "process_image_path", lambda pid: r"C:\Windows\notepad.exe")
    monkeypatch.setattr(server, "post_close", _boom)
    monkeypatch.setattr(server, "terminate_process", _boom)

    result = json.loads(server.close_window(hwnd=7, force=True))

    assert result["dry_run"] is True
    assert result["action"] == "close_window"
    assert result["process"] == "notepad.exe"
    assert result["force"] is True


def test_window_activate_tab_passes_dry_run_to_chrome(dry, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (7, "Chrome"))
    monkeypatch.setattr(
        server, "chrome_tab_activate",
        lambda hwnd, index=None, tab_title="", dry_run=False: (
            calls.append({"hwnd": hwnd, "index": index, "tab_title": tab_title,
                          "dry_run": dry_run})
            or {"dry_run": True, "activated": False, "would_activate": True,
                "hwnd": 77, "index": 2, "title": "Docs", "foreground": False}
        ),
    )

    result = json.loads(server.window("activate_tab", hwnd=7, index=2))

    assert calls == [{"hwnd": 7, "index": 2, "tab_title": "", "dry_run": True}]
    assert result["dry_run"] is True
    assert result["would_activate"] is True
    assert result["title"] == "Docs"
    assert dry[-1] == (
        "tab_activate",
        {"browser_hwnd": 7, "hwnd": 77, "title": "Docs",
         "foreground": False, "dry_run": True},
    )


def test_dexter_act_does_not_start_the_model(dry, monkeypatch):
    monkeypatch.setattr(server, "_ensure_dexter_server", _boom)
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (7, "Notepad"))

    result = json.loads(server.dexter_act("Click the File menu.", window="Notepad"))

    assert result["dry_run"] is True
    assert result["action"] == "dexter_act"
    assert result["hwnd"] == 7
    assert "not invoked" in result["note"]
    assert dry[-1][1]["dry_run"] is True
