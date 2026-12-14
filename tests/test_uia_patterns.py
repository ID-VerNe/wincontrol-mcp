"""Pattern-driven UIA actions: no mouse, no foreground window required."""

from __future__ import annotations

import sys

import pytest

from wincontrol_mcp import uia


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class _Pattern:
    """Records every call it receives and returns ``ok``."""

    def __init__(self, record, label, ok=True):
        self._record, self._label, self._ok = record, label, ok

    def _log(self, method, *args):
        self._record.append((self._label, method) + args)
        return self._ok

    def Invoke(self):
        return self._log("Invoke")

    def DoDefaultAction(self):
        return self._log("DoDefaultAction")

    def Select(self):
        return self._log("Select")

    def SetValue(self, value):
        return self._log("SetValue", value)


class _Expand(_Pattern):
    def __init__(self, record, ok=True, state=uia.STATE_COLLAPSED):
        super().__init__(record, "ExpandCollapse", ok)
        self.state = state

    @property
    def ExpandCollapseState(self):
        return self.state

    def Expand(self):
        ok = self._log("Expand")
        self.state = uia.STATE_EXPANDED
        return ok

    def Collapse(self):
        ok = self._log("Collapse")
        self.state = uia.STATE_COLLAPSED
        return ok


class _Selection(_Pattern):
    def __init__(self, record, ok=True, selected=False):
        super().__init__(record, "SelectionItem", ok)
        self.selected = selected

    @property
    def IsSelected(self):
        return self.selected

    def Select(self):
        ok = self._log("Select")
        self.selected = ok
        return ok


class _Value(_Pattern):
    def __init__(self, record, ok=True, readonly=False, value=""):
        super().__init__(record, "Value", ok)
        self.readonly, self.value = readonly, value

    @property
    def IsReadOnly(self):
        return self.readonly

    @property
    def Value(self):
        return self.value

    def SetValue(self, value):
        ok = self._log("SetValue", value)
        if ok:
            self.value = value
        return ok


class _NoopValue(_Value):
    """Accepts SetValue and keeps its own text - Explorer's address bar."""

    def SetValue(self, value):
        self._log("SetValue", value)
        return True


class _BlindValue(_Value):
    """Raises on every read, so a read-back is impossible."""

    @property
    def Value(self):
        raise RuntimeError("provider does not expose Value")


class FakeControl:
    """Minimal UIA control: only the patterns you pass in are supported."""

    def __init__(self, name="Submit", role="ButtonControl", bbox=(100, 100, 300, 140),
                 children=(), invoke=None, legacy=None, expand=None, select=None, value=None):
        self.Name = name
        self.ControlTypeName = role
        self.AutomationId = ""
        self.BoundingRectangle = _Rect(*bbox)
        self._children = list(children)
        self.invoke, self.legacy = invoke, legacy
        self.expand, self.select, self.value = expand, select, value

    def GetChildren(self):
        return list(self._children)

    def GetInvokePattern(self):
        return self.invoke

    def GetLegacyIAccessiblePattern(self):
        return self.legacy

    def GetExpandCollapsePattern(self):
        return self.expand

    def GetSelectionItemPattern(self):
        return self.select

    def GetValuePattern(self):
        return self.value


@pytest.fixture(autouse=True)
def _virtual_desktop(monkeypatch):
    from wincontrol_mcp.win32 import dpi

    monkeypatch.setattr(dpi, "virtual_screen", lambda: (0, 0, 7680, 1600))


@pytest.fixture
def install(monkeypatch):
    def _install(control):
        monkeypatch.setattr(uia, "_roots", lambda *a, **k: [control])
        return control

    return _install


def test_patterns_lists_only_supported_ones():
    record = []
    control = FakeControl(invoke=_Pattern(record, "Invoke"),
                          value=_Value(record, value="hello"))
    assert uia.patterns(control) == ["Invoke", "Value"]


def test_invoke_prefers_invoke_pattern(install):
    calls = []
    install(FakeControl(invoke=_Pattern(calls, "Invoke"),
                        legacy=_Pattern(calls, "LegacyIAccessible")))
    result = uia.act(1, "Submit", "invoke")
    assert result["via"] == "InvokePattern"
    assert calls == [("Invoke", "Invoke")]


def test_invoke_falls_back_to_legacy_default_action(install):
    calls = []
    install(FakeControl(invoke=_Pattern(calls, "Invoke", ok=False),
                        legacy=_Pattern(calls, "LegacyIAccessible")))
    result = uia.act(1, "Submit", "invoke")
    assert result["via"] == "LegacyIAccessiblePattern"
    assert calls == [("Invoke", "Invoke"), ("LegacyIAccessible", "DoDefaultAction")]


def test_invoke_without_patterns_names_the_missing_one(install):
    install(FakeControl())
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "Submit", "invoke")
    message = str(excinfo.value)
    assert "InvokePattern" in message
    assert "supported patterns: none" in message


def test_click_can_fall_back_to_selection_item(install):
    """A list/dropdown item that only exposes SelectionItem is still clickable."""
    calls = []
    install(FakeControl("5 minutes", role="ListItemControl",
                        select=_Selection(calls, selected=False)))
    result = uia.act(1, "5 minutes", "click")
    assert result["via"] == "SelectionItemPattern"
    assert result["selected"] is True
    assert calls == [("SelectionItem", "Select")]


def test_expand_is_a_noop_when_already_expanded(install):
    calls = []
    control = install(FakeControl("Screen and sleep", expand=_Expand(calls, state=uia.STATE_EXPANDED)))
    result = uia.act(1, "Screen and sleep", "expand")
    assert result["noop"] is True
    assert result["state"] == "expanded"
    assert calls == []
    assert control.expand.state == uia.STATE_EXPANDED


def test_expand_calls_pattern_and_reports_new_state(install):
    calls = []
    install(FakeControl("Screen and sleep", expand=_Expand(calls)))
    result = uia.act(1, "Screen and sleep", "expand")
    assert result["via"] == "ExpandCollapsePattern"
    assert result["state"] == "expanded"
    assert calls == [("ExpandCollapse", "Expand")]


def test_collapse_reports_failure_with_state(install):
    calls = []
    install(FakeControl("Screen and sleep",
                        expand=_Expand(calls, ok=False, state=uia.STATE_EXPANDED)))
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "Screen and sleep", "collapse")
    assert "Collapse()" in str(excinfo.value)
    assert "expanded" in str(excinfo.value)


def test_select_is_a_noop_when_already_selected(install):
    calls = []
    install(FakeControl("5 minutes", select=_Selection(calls, selected=True)))
    result = uia.act(1, "5 minutes", "select")
    assert result["noop"] is True
    assert calls == []


def test_set_value_writes_and_reads_back(install):
    calls = []
    install(FakeControl("Width", role="EditControl",
                        value=_Value(calls, value="10")))
    result = uia.act(1, "Width", "set_value", value="15")
    assert result["via"] == "ValuePattern"
    assert result["value"] == "15"
    assert result["applied"] is True
    assert calls == [("Value", "SetValue", "15")]


def test_set_value_flags_a_control_that_ignores_the_pattern(install):
    """Explorer's address bar accepts SetValue and keeps its text (#35)."""
    calls = []
    install(FakeControl("地址栏", role="EditControl",
                        value=_NoopValue(calls, value="此电脑")))
    result = uia.act(1, "地址栏", "set_value", value=r"C:\Windows")
    assert result["via"] == "ValuePattern"
    assert result["value"] == "此电脑"
    assert result["applied"] is False
    assert calls == [("Value", "SetValue", r"C:\Windows")]


def test_set_value_reports_unknown_when_value_is_unreadable(install):
    install(FakeControl("Width", role="EditControl",
                        value=_BlindValue([], value="10")))
    result = uia.act(1, "Width", "set_value", value="15")
    assert result["value"] is None
    assert result["applied"] is None


def test_set_value_can_clear_a_field(install):
    calls = []
    install(FakeControl("Width", role="EditControl", value=_Value(calls, value="10")))
    result = uia.act(1, "Width", "set_value", value="")
    assert result["value"] == ""
    assert calls == [("Value", "SetValue", "")]


def test_set_value_refuses_read_only_control(install):
    calls = []
    install(FakeControl("Version", role="EditControl",
                        value=_Value(calls, readonly=True, value="1.0")))
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "Version", "set_value", value="2.0")
    assert "read-only" in str(excinfo.value)
    assert calls == []


def test_act_reports_candidates_when_nothing_matches(install):
    install(FakeControl("Subtotal", role="TextControl"))
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "Subm", "invoke")
    message = str(excinfo.value)
    assert "no visible element" in message
    assert "Subtotal" in message


def test_act_rejects_unknown_action(install):
    install(FakeControl(invoke=_Pattern([], "Invoke")))
    with pytest.raises(ValueError):
        uia.act(1, "Submit", "teleport")


def test_planned_via_mirrors_activation_order():
    assert uia.planned_via("click", ["SelectionItem", "LegacyIAccessible"]) == \
        "LegacyIAccessiblePattern"
    assert uia.planned_via("invoke", ["SelectionItem"]) is None
    assert uia.planned_via("select", ["SelectionItem"]) == "SelectionItemPattern"
    assert uia.planned_via("set_value", ["Value"]) == "ValuePattern"
    assert uia.planned_via("expand", ["Invoke"]) is None


def test_missing_uiautomation_names_package_and_interpreter(monkeypatch):
    """The old failure was a bare ModuleNotFoundError with no install hint."""
    monkeypatch.setitem(sys.modules, "uiautomation", None)
    with pytest.raises(RuntimeError) as excinfo:
        uia._auto()
    message = str(excinfo.value)
    assert "uiautomation>=2.0.29" in message
    assert sys.executable in message


def _nested(depth, leaf):
    """A chain of `depth` unnamed containers with `leaf` at the bottom."""
    node = leaf
    for _ in range(depth):
        node = FakeControl(role="PaneControl", children=[node])
    return node


def test_select_reaches_a_winui_dropdown_item_by_default(install):
    """Settings' scaling dropdown sits ~11 levels deep; the old depth 8 lost it (#40)."""
    calls = []
    leaf = FakeControl("125% (推荐)", role="ListItemControl",
                       select=_Selection(calls, selected=False))
    install(_nested(11, leaf))
    assert uia.act(1, "125%", "select")["selected"] is True
    assert calls == [("SelectionItem", "Select")]


def test_the_old_depth_really_missed_that_item(install):
    """The default is what changed, so the test must fail at the old value."""
    install(_nested(11, FakeControl("125% (推荐)", role="ListItemControl",
                                    select=_Selection([], selected=False))))
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "125%", "select", max_depth=8)
    assert "searched to depth 8" in str(excinfo.value)


def test_act_miss_names_the_depth_boundary(install):
    install(_nested(15, FakeControl("125% (推荐)", role="ListItemControl")))
    with pytest.raises(RuntimeError) as excinfo:
        uia.act(1, "125%", "select")
    message = str(excinfo.value)
    assert f"searched to depth {uia.DEFAULT_MAX_DEPTH}" in message
    assert "raise max_depth" in message


def test_find_reports_the_depth_it_searched(install):
    install(FakeControl("Subtotal", role="TextControl"))
    miss = uia.find(1, "nothing like this")
    assert miss["found"] is False
    assert miss["max_depth"] == uia.DEFAULT_MAX_DEPTH
    assert "raise max_depth" in miss["error"]
    hit = uia.find(1, "Subtotal")
    assert hit["found"] is True
    assert hit["max_depth"] == uia.DEFAULT_MAX_DEPTH


def test_find_misses_the_deep_item_at_the_old_depth(install):
    """Counter-proof for find, mirroring the act test above."""
    install(_nested(11, FakeControl("125% (推荐)", role="ListItemControl")))
    assert uia.find(1, "125%", role="ListItem")["found"] is True
    shallow = uia.find(1, "125%", role="ListItem", max_depth=8)
    assert shallow["found"] is False
    assert "searched to depth 8" in shallow["error"]


def test_miss_hint_blames_the_budget_when_the_scan_was_cut_short():
    """A truncated scan never reached max_depth, so "raise max_depth" is wrong."""
    hint = uia.miss_hint(12, {"scanned": 2000, "truncated": True, "depth_reached": 10})
    assert "stopped early" in hint
    assert "reached depth 10" in hint
    assert "raise max_depth" not in hint
    assert "timeout" in hint and "max_nodes" in hint
