"""ui(click) background fallback and the pattern-action entry points."""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wincontrol_mcp import server

ELEMENT = {
    "role": "Button",
    "name": "Submit",
    "bbox": [10, 20, 110, 60],
    "center": [60, 40],
    "patterns": ["Invoke"],
}


def _pattern_reply(wid, name, action, **kwargs):
    return {
        "hwnd": wid,
        "action": action,
        "element": dict(ELEMENT),
        "patterns": ["Invoke"],
        "stats": {},
        "via": "InvokePattern",
        "ok": True,
    }


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "设置"))
    monkeypatch.setattr(server, "_ensure_injectable", lambda *a, **k: None)
    monkeypatch.setattr(server, "is_minimized", lambda wid: False)
    monkeypatch.setattr(server, "foreground_window", lambda: 7)
    monkeypatch.setattr(
        server.uia_mod,
        "find",
        lambda wid, name, role=None, timeout=0.0, **kwargs: {
            "found": True,
            "candidates": [dict(ELEMENT)],
            "element": dict(ELEMENT),
            "scanned": 1,
            "truncated": False,
            "elapsed_s": 0.0,
        },
    )


def test_auto_falls_back_to_pattern_when_foreground_is_locked(monkeypatch):
    clicks, acts = [], []
    monkeypatch.setattr(server, "focus_only", lambda wid: False)
    monkeypatch.setattr(server, "click", lambda *a, **k: clicks.append(a) or "clicked")
    monkeypatch.setattr(
        server.uia_mod, "act",
        lambda wid, name, action, **k: acts.append((name, action)) or _pattern_reply(wid, name, action),
    )

    payload = json.loads(server.click_element(name="Submit"))

    assert payload["ok"] is True
    assert payload["via"] == "InvokePattern"
    assert payload["fallback"] == "pattern"
    assert clicks == []
    assert acts == [("Submit", "click")]


def test_auto_still_clicks_physically_when_window_can_be_focused(monkeypatch):
    clicks = []
    monkeypatch.setattr(server, "focus_only", lambda wid: True)
    monkeypatch.setattr(
        server, "click",
        lambda x, y, button="left", double=False: clicks.append((x, y)) or "clicked",
    )
    monkeypatch.setattr(server.uia_mod, "act", lambda *a, **k: pytest.fail("pattern path must not run"))

    payload = json.loads(server.click_element(name="Submit"))

    assert payload["via"] == "mouse"
    assert clicks == [(60, 40)]


def test_mouse_mode_still_refuses_a_background_window(monkeypatch):
    monkeypatch.setattr(server, "focus_only", lambda wid: False)
    monkeypatch.setattr(server, "click", lambda *a, **k: pytest.fail("must not click"))
    monkeypatch.setattr(server.uia_mod, "act", lambda *a, **k: pytest.fail("mode=mouse must not use patterns"))

    with pytest.raises(ToolError) as excinfo:
        server.click_element(name="Submit", mode="mouse")

    message = str(excinfo.value)
    assert "refusing to click" in message
    assert "mode='pattern'" in message


def test_mouse_mode_with_focus_false_keeps_the_legacy_pixel_click(monkeypatch):
    clicks = []
    monkeypatch.setattr(server, "focus_only", lambda wid: pytest.fail("focus=False must not focus"))
    monkeypatch.setattr(
        server, "click",
        lambda x, y, button="left", double=False: clicks.append((x, y)) or "clicked",
    )

    payload = json.loads(server.click_element(name="Submit", mode="mouse", focus=False))

    assert payload["via"] == "mouse"
    assert clicks == [(60, 40)]


def test_pattern_mode_never_touches_foreground_or_mouse(monkeypatch):
    monkeypatch.setattr(server, "focus_only", lambda wid: pytest.fail("pattern mode must not focus"))
    monkeypatch.setattr(server, "click", lambda *a, **k: pytest.fail("pattern mode must not click"))
    monkeypatch.setattr(server.uia_mod, "act", _pattern_reply)

    payload = json.loads(server.click_element(name="Submit", mode="pattern"))

    assert payload["via"] == "InvokePattern"
    assert "fallback" not in payload


def test_auto_reports_both_failures(monkeypatch):
    monkeypatch.setattr(server, "focus_only", lambda wid: False)

    def boom(*args, **kwargs):
        raise RuntimeError("needs InvokePattern, supported patterns: none")

    monkeypatch.setattr(server.uia_mod, "act", boom)

    with pytest.raises(ToolError) as excinfo:
        server.click_element(name="Submit")

    message = str(excinfo.value)
    assert "background" in message
    assert "InvokePattern" in message


def test_pattern_mode_rejects_non_primary_clicks():
    with pytest.raises(ToolError) as excinfo:
        server.click_element(name="Submit", mode="pattern", button="right")
    assert "primary action" in str(excinfo.value)


def test_auto_refuses_right_click_on_a_background_window(monkeypatch):
    """A pattern can only emulate a plain activation, so never fake a right click."""
    monkeypatch.setattr(server, "focus_only", lambda wid: False)
    monkeypatch.setattr(server, "click", lambda *a, **k: pytest.fail("must not click"))
    monkeypatch.setattr(server.uia_mod, "act", lambda *a, **k: pytest.fail("must not activate"))

    for kwargs in ({"button": "right"}, {"button": "middle"}, {"double": True}):
        with pytest.raises(ToolError) as excinfo:
            server.click_element(name="Submit", **kwargs)
        assert "left click" in str(excinfo.value)


def test_dry_run_invoke_does_not_audit_a_value(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")

    payload = json.loads(server.ui("invoke", hwnd=42, name="Submit"))

    assert "len" not in payload
    assert "preview" not in payload


def test_pattern_mode_restores_minimized_window_without_activating(monkeypatch):
    shown = []
    monkeypatch.setattr(server, "is_minimized", lambda wid: True)
    monkeypatch.setattr(
        server, "show_window",
        lambda wid, restore=False, activate=True: shown.append((restore, activate)),
    )
    monkeypatch.setattr(server.uia_mod, "act", _pattern_reply)

    server.click_element(name="Submit", mode="pattern")

    assert shown == [(True, False)]


def test_unknown_mode_is_rejected():
    with pytest.raises(ToolError) as excinfo:
        server.click_element(name="Submit", mode="warp")
    assert "mode must be one of" in str(excinfo.value)


def test_ui_routes_pattern_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(
        server, "pattern_element",
        lambda **k: calls.append(k) or "ok",
    )
    for action in server._PATTERN_ACTIONS:
        server.ui(action, hwnd=42, name="Submit", value="5")

    assert [c["action"] for c in calls] == list(server._PATTERN_ACTIONS)
    assert all(c["name"] == "Submit" for c in calls)


def test_ui_requires_a_name_for_pattern_actions():
    with pytest.raises(ToolError):
        server.ui("invoke", hwnd=42)

def test_ui_rejects_unknown_action():
    with pytest.raises(ToolError) as excinfo:
        server.ui("teleport", hwnd=42, name="Submit")
    assert "set_value" in str(excinfo.value)


def test_dry_run_invoke_reports_the_planned_pattern(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    monkeypatch.setattr(server.uia_mod, "act", lambda *a, **k: pytest.fail("dry run must not act"))

    payload = json.loads(server.ui("invoke", hwnd=42, name="Submit"))

    assert payload["dry_run"] is True
    assert payload["via"] == "InvokePattern"
    assert payload["pattern_action"] == "invoke"
    assert payload["action"] == "ui_pattern"


def test_dry_run_set_value_refuses_when_pattern_is_missing(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")

    with pytest.raises(ToolError) as excinfo:
        server.ui("set_value", hwnd=42, name="Submit", value="5")

    assert "no set_value pattern" in str(excinfo.value)


def test_minimized_window_is_restored_before_the_search(monkeypatch):
    """A minimized window has no on-screen bbox, so restore has to come first."""
    order = []
    monkeypatch.setattr(server, "is_minimized", lambda wid: True)
    monkeypatch.setattr(server, "show_window", lambda wid, restore=False: order.append("restore"))
    monkeypatch.setattr(
        server.uia_mod, "find",
        lambda *a, **k: order.append("find") or {
            "found": True,
            "candidates": [dict(ELEMENT)],
            "element": dict(ELEMENT),
            "scanned": 1,
            "truncated": False,
            "elapsed_s": 0.0,
        },
    )
    monkeypatch.setattr(server, "focus_only", lambda wid: True)
    monkeypatch.setattr(
        server, "click",
        lambda x, y, button="left", double=False: order.append("click") or "clicked",
    )

    json.loads(server.click_element(name="Submit"))

    assert order == ["restore", "find", "click"]


def test_pattern_element_reports_via_and_audits(monkeypatch):
    audits = []
    monkeypatch.setattr(server, "_audit", lambda action, detail=None: audits.append((action, detail)))
    monkeypatch.setattr(server.uia_mod, "act", _pattern_reply)

    payload = json.loads(server.pattern_element(hwnd=42, name="Submit", action="invoke"))

    assert payload["ok"] is True
    assert payload["via"] == "InvokePattern"
    assert payload["element"]["name"] == "Submit"
    assert audits[0][0] == "ui_pattern"
    assert audits[0][1]["via"] == "InvokePattern"


def test_set_value_accepts_an_empty_string_to_clear_the_field(monkeypatch):
    seen = {}

    def fake_act(wid, name, action, **kwargs):
        seen.update(kwargs)
        return _pattern_reply(wid, name, action)

    monkeypatch.setattr(server.uia_mod, "act", fake_act)

    json.loads(server.ui("set_value", hwnd=42, name="Width", value=""))

    assert seen["value"] == ""


def test_set_value_without_a_value_is_rejected(monkeypatch):
    monkeypatch.setattr(server.uia_mod, "act", lambda *a, **k: pytest.fail("must not act"))

    with pytest.raises(ToolError) as excinfo:
        server.ui("set_value", hwnd=42, name="Width")

    assert 'value=""' in str(excinfo.value)


def test_audit_masks_the_value_written_by_set_value(monkeypatch):
    audits = []
    monkeypatch.setattr(server, "_audit", lambda action, detail=None: audits.append((action, detail)))
    monkeypatch.setattr(server.uia_mod, "act", _pattern_reply)

    server.pattern_element(hwnd=42, name="Width", action="set_value", value="hunter2!")

    detail = audits[0][1]
    assert "value" not in detail
    assert detail["len"] == 8
    assert "hunter2!" not in json.dumps(detail)
