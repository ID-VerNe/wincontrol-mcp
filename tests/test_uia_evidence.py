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


def test_element_from_point_unavailable_returns_none(monkeypatch):
    monkeypatch.setattr(uia_mod, "_auto", lambda: (_ for _ in ()).throw(RuntimeError("no uia")))
    assert uia_mod.element_from_point(10, 20) is None


def test_value_of_reads_value_pattern():
    result = uia_mod.value_of(42, "Address")
    assert result["found"] is True
    assert result["value"] == "C:\\Users\\VerNe"
    assert result["readonly"] is False


def test_value_of_missing_element():
    result = uia_mod.value_of(42, "Nope")
    assert result["found"] is False
    assert result["value"] is None
