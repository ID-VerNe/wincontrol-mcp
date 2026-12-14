"""UIA helpers used by expect and dexter evidence: read-only, mockable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from wincontrol_mcp import uia as uia_mod


class _FakePat:
    Value = "C:\\Users\\VerNe"
    IsReadOnly = False


class _FakeCtrl:
    Name = "Address"
    AutomationId = "address"
    ControlTypeName = "EditControl"
    BoundingRectangle = SimpleNamespace(left=0, top=0, right=100, bottom=20)

    def GetChildren(self):
        return []

    def GetValuePattern(self):
        return _FakePat()


class _FakeRoot:
    def ControlFromPoint(self, x, y):
        return _FakeCtrl()


class _FakeAuto:
    def GetRootControl(self):
        return _FakeRoot()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(uia_mod, "_auto", lambda: _FakeAuto())
    monkeypatch.setattr(
        uia_mod, "_roots", lambda hwnd, include_renderer=True: [_FakeCtrl()]
    )
    monkeypatch.setattr(uia_mod, "_is_visible", lambda info, desktop: True)


def test_element_from_point_returns_info():
    info = uia_mod.element_from_point(10, 20)
    assert info is not None
    assert info["name"] == "Address"
    assert info["role"] == "Edit"
    assert info["automation_id"] == "address"
    assert info["point"] == [10, 20]
    assert "Value" in info["patterns"]


def test_element_from_point_unavailable_raises(monkeypatch):
    # "could not inspect" must stay distinguishable from "pointed at nothing";
    # dexter_act maps this exception to element_after_status=uia_unavailable.
    monkeypatch.setattr(
        uia_mod, "_auto", lambda: (_ for _ in ()).throw(RuntimeError("no uia"))
    )
    with pytest.raises(RuntimeError, match="ControlFromPoint"):
        uia_mod.element_from_point(10, 20)


def test_element_from_point_returns_none_on_blank_area(monkeypatch):
    class _BlankRoot:
        def ControlFromPoint(self, x, y):
            return None

    class _BlankAuto:
        def GetRootControl(self):
            return _BlankRoot()

    monkeypatch.setattr(uia_mod, "_auto", lambda: _BlankAuto())
    assert uia_mod.element_from_point(10, 20) is None


def test_element_from_point_survives_pattern_failure(monkeypatch):
    class _BrokenPatternCtrl(_FakeCtrl):
        def GetValuePattern(self):
            raise RuntimeError("provider died")

    class _Root:
        def ControlFromPoint(self, x, y):
            return _BrokenPatternCtrl()

    class _Auto:
        def GetRootControl(self):
            return _Root()

    monkeypatch.setattr(uia_mod, "_auto", lambda: _Auto())
    info = uia_mod.element_from_point(1, 2)
    assert info["patterns"] == []


def test_read_element_returns_value_from_same_control():
    result = uia_mod.read_element(42, "Address", want_value=True)
    assert result["found"] is True
    assert result["value"] == "C:\\Users\\VerNe"
    assert result["readonly"] is False
    assert result["element"]["name"] == "Address"


def test_read_element_without_value_skips_pattern(monkeypatch):
    class _NoValueCtrl(_FakeCtrl):
        def GetValuePattern(self):
            raise AssertionError("want_value=False must not touch ValuePattern")

    monkeypatch.setattr(
        uia_mod, "_roots", lambda hwnd, include_renderer=True: [_NoValueCtrl()]
    )
    result = uia_mod.read_element(42, "Address")
    assert result["found"] is True
    assert "value" not in result


def test_read_element_reports_missing_value_pattern(monkeypatch):
    class _NoPatternCtrl(_FakeCtrl):
        def GetValuePattern(self):
            return None

    monkeypatch.setattr(
        uia_mod, "_roots", lambda hwnd, include_renderer=True: [_NoPatternCtrl()]
    )
    result = uia_mod.read_element(42, "Address", want_value=True)
    assert result["found"] is True
    assert result["value"] is None
    assert result["value_error"] == "control has no ValuePattern"


def test_value_of_reads_value_pattern():
    result = uia_mod.value_of(42, "Address")
    assert result["found"] is True
    assert result["value"] == "C:\\Users\\VerNe"
    assert result["readonly"] is False


def test_value_of_missing_element():
    result = uia_mod.value_of(42, "Nope")
    assert result["found"] is False
    assert result["value"] is None
