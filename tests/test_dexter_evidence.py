"""dexter_act result enrichment: click target and foreground evidence."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from wincontrol_mcp import server


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_dexter_touch", lambda: None)
    monkeypatch.setattr(server, "_ensure_dexter_server", lambda: None)
    monkeypatch.setattr(server, "_ensure_injectable", lambda wid, context="": None)
    monkeypatch.setattr(server, "DEXTER_PYTHON", __file__)
    monkeypatch.setattr(server, "DEXTER_DRIVER", __file__)
    monkeypatch.setattr(server, "DEXTER_SERVER_DIR", os.path.dirname(__file__))
    monkeypatch.setattr(server, "virtual_screen", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "Calculator"))
    monkeypatch.setattr(server, "window_title", lambda wid: "Calculator")
    monkeypatch.setattr(server, "is_minimized", lambda wid: False)
    monkeypatch.setattr(server, "extended_frame_rect", lambda wid: (0, 0, 1280, 800))
    monkeypatch.setattr(server, "focus_only", lambda wid: True)
    monkeypatch.setattr(server, "dpi_scale", lambda wid: 1.0)
    monkeypatch.setattr(server, "input_cursor_pos", lambda: (10, 20))
    monkeypatch.setattr(
        server,
        "_foreground_snapshot",
        lambda: {"hwnd": 42, "title": "Calculator", "class": "ApplicationFrameWindow", "pid": 100},
    )
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        server,
        "user32",
        SimpleNamespace(IsWindow=lambda wid: True, SetCursorPos=lambda x, y: 1),
    )
    monkeypatch.setattr(
        server.uia_mod,
        "element_from_point",
        lambda x, y: {
            "role": "Button",
            "name": "7",
            "automation_id": "num7Button",
            "bbox": [x, y, x + 20, y + 20],
            "point": [x, y],
            "bbox_hit": True,
            "point_offset": [0, 0],
        },
    )


def _driver_result(monkeypatch, result: dict, captured: dict | None = None):
    stdout = "RESULT_JSON " + json.dumps(result)

    def fake_run(argv, **kwargs):
        if captured is not None:
            captured["argv"] = argv
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    monkeypatch.setattr(server.subprocess, "run", fake_run)


def test_dexter_act_reports_click_evidence(monkeypatch):
    _driver_result(
        monkeypatch,
        {
            "finished": True,
            "executed": [{"gesture": "left_click", "row": 1, "x": 100, "y": 200}],
            "capture": [0, 0, 1280, 800],
        },
    )
    payload = json.loads(server.dexter_act("Click 7", hwnd=42, restore_cursor=False))
    assert payload["title_before"] == "Calculator"
    assert payload["title_after"] == "Calculator"
    assert payload["foreground_after"]["hwnd"] == 42
    assert payload["cursor_after"] == [10, 20]
    assert payload["element_after"]["name"] == "7"
    assert payload["element_after"]["point"] == [100, 200]
    assert payload["element_after_status"] == "found"


def test_dexter_act_element_after_none_without_click(monkeypatch):
    _driver_result(
        monkeypatch,
        {
            "finished": False,
            "executed": [{"gesture": "move", "row": 0, "x": 1, "y": 2}],
            "error": "model reported impossible",
        },
    )
    payload = json.loads(server.dexter_act("Click nothing", hwnd=42, restore_cursor=False))
    assert payload["element_after"] is None
    assert payload["element_after_status"] == "no_gesture"
    assert payload["title_after"] == "Calculator"


def test_dexter_act_element_after_blank_area(monkeypatch):
    monkeypatch.setattr(server.uia_mod, "element_from_point", lambda x, y: None)
    _driver_result(
        monkeypatch,
        {"finished": True, "executed": [{"gesture": "left_click", "x": 5, "y": 6}]},
    )
    payload = json.loads(server.dexter_act("Click the canvas", hwnd=42, restore_cursor=False))
    assert payload["element_after"] is None
    assert payload["element_after_status"] == "no_element_at_point"
    assert "element_after_error" not in payload


def test_dexter_act_flags_bbox_mismatch(monkeypatch):
    # The point resolves to an element whose bbox excludes it: report the
    # coordinate-space symptom instead of claiming a confirmed hit (#31).
    monkeypatch.setattr(
        server.uia_mod,
        "element_from_point",
        lambda x, y: {
            "role": "Button",
            "name": "7",
            "bbox": [0, 0, 20, 20],
            "point": [x, y],
            "bbox_hit": False,
            "point_offset": [280, 380],
        },
    )
    _driver_result(
        monkeypatch,
        {"finished": True, "executed": [{"gesture": "left_click", "x": 300, "y": 400}]},
    )
    payload = json.loads(server.dexter_act("Click 7", hwnd=42, restore_cursor=False))
    assert payload["element_after_status"] == "bbox_mismatch"
    assert payload["element_after"]["point_offset"] == [280, 380]


def test_dexter_act_element_after_without_bbox_is_unverified(monkeypatch):
    # Element came back but with no usable bbox: nothing proves it covers the
    # point, so "found" would overstate the evidence.
    monkeypatch.setattr(
        server.uia_mod,
        "element_from_point",
        lambda x, y: {"role": "Pane", "name": "Desktop", "bbox": None, "point": [x, y]},
    )
    _driver_result(
        monkeypatch,
        {"finished": True, "executed": [{"gesture": "left_click", "x": 300, "y": 400}]},
    )
    payload = json.loads(server.dexter_act("Click it", hwnd=42, restore_cursor=False))
    assert payload["element_after_status"] == "found_unverified"


def test_dexter_act_element_after_uia_unavailable(monkeypatch):
    def boom(x, y):
        raise RuntimeError("ControlFromPoint(5, 6) failed: COM error")

    monkeypatch.setattr(server.uia_mod, "element_from_point", boom)
    _driver_result(
        monkeypatch,
        {"finished": True, "executed": [{"gesture": "left_click", "x": 5, "y": 6}]},
    )
    payload = json.loads(server.dexter_act("Click something", hwnd=42, restore_cursor=False))
    assert payload["element_after"] is None
    assert payload["element_after_status"] == "uia_unavailable"
    assert "COM error" in payload["element_after_error"]


def test_dexter_act_forwards_type_after_and_enter(monkeypatch):
    captured = {}
    _driver_result(
        monkeypatch,
        {"finished": True, "executed": [{"gesture": "left_click", "x": 5, "y": 6}]},
        captured,
    )
    server.dexter_act(
        "Click the name field",
        hwnd=42,
        type_after="renamed folder",
        press_enter=True,
        restore_cursor=False,
    )
    argv = captured["argv"]
    assert "--type-after" in argv
    assert argv[argv.index("--type-after") + 1] == "renamed folder"
    assert "--press-enter" in argv
