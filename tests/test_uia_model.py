"""Pure model tests for the UIA tree/search helpers (no COM needed)."""

from __future__ import annotations

from wincontrol_mcp import uia


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class FakeControl:
    def __init__(self, name="", role="PaneControl", bbox=(100, 100, 300, 140),
                 children=(), automation_id=""):
        self.Name = name
        self.ControlTypeName = role
        self.AutomationId = automation_id
        self.BoundingRectangle = _Rect(*bbox)
        self._children = list(children)

    def GetChildren(self):
        return list(self._children)


def test_role_name_strips_control_suffix():
    assert uia.role_name("ButtonControl") == "Button"
    assert uia.role_name("Pane") == "Pane"
    assert uia.role_name("") == "Unknown"


def test_find_exact_name_and_role():
    button = FakeControl("Submit", "ButtonControl", automation_id="ok")
    root = FakeControl("Form", children=[button])
    result = uia.find_in_roots([root], "submit", role="Button")
    assert result["found"] is True
    assert result["element"]["name"] == "Submit"
    assert result["element"]["center"] == [200, 120]
    assert result["candidates"][0]["score"] == 1.0


def test_role_filter_can_miss():
    root = FakeControl("Form", children=[FakeControl("Submit", "ButtonControl")])
    result = uia.find_in_roots([root], "Submit", role="Edit")
    assert result["found"] is False
    assert result["candidates"] == []


def test_prefix_match_wins_over_fuzzy_candidates():
    root = FakeControl("Form", children=[
        FakeControl("Submit form", "ButtonControl"),
        FakeControl("Subtotal", "TextControl"),
        FakeControl("Reset", "ButtonControl"),
    ])
    result = uia.find_in_roots([root], "Subm")
    assert result["found"] is True
    assert result["candidates"][0]["name"] == "Submit form"


def test_fuzzy_only_is_not_a_hit():
    root = FakeControl("Form", children=[FakeControl("Subtotal", "TextControl")])
    result = uia.find_in_roots([root], "Subm")
    assert result["found"] is False
    assert result["candidates"]


def test_offscreen_and_empty_rects_are_skipped():
    root = FakeControl("Form", children=[
        FakeControl("Hidden", bbox=(-5000, -5000, -4900, -4900)),
        FakeControl("Flat", bbox=(100, 100, 100, 100)),
    ])
    result = uia.find_in_roots([root], "Hidden")
    assert result["found"] is False


def test_long_names_are_truncated_but_measured():
    control = FakeControl("x" * 260)
    info = uia.element_info(control)
    assert info["name_len"] == 260
    assert len(info["name"]) == uia.MAX_NAME_CHARS
    assert info["name"].endswith("…")
