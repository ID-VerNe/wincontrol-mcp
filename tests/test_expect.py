"""expect(): read-only assertions, with a screenshot/UIA bundle on failure."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image
from mcp.server.mcpserver.exceptions import ToolError

from wincontrol_mcp import server, vision


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "EVIDENCE_DIR", str(tmp_path / "evidence"))
    monkeypatch.setattr(server, "find_window", lambda title: 42)
    monkeypatch.setattr(server, "window_title", lambda wid: "Downloads")
    monkeypatch.setattr(server, "window_state", lambda wid: "normal")
    monkeypatch.setattr(server, "window_class", lambda wid: "CabinetWClass")
    monkeypatch.setattr(server, "window_pid", lambda wid: 100)
    monkeypatch.setattr(server, "window_rect", lambda wid: (0, 0, 800, 600))
    monkeypatch.setattr(
        server,
        "_foreground_snapshot",
        lambda: {"hwnd": 42, "title": "Downloads", "class": "CabinetWClass", "pid": 100},
    )
    monkeypatch.delenv("WINCONTROL_DRY_RUN", raising=False)


def _payload(call) -> dict:
    return json.loads(call)


def test_expect_window_found():
    payload = _payload(server.expect("window", title="Downloads"))
    assert payload["ok"] is True
    assert payload["kind"] == "window"
    assert payload["actual"]["title"] == "Downloads"
    assert payload["actual"]["state"] == "normal"
    assert payload["actual"]["hwnd"] == 42


def test_expect_window_missing_honors_exists_false(monkeypatch):
    monkeypatch.setattr(server, "find_window", lambda title: None)
    payload = _payload(server.expect("window", title="Nope", exists=False))
    assert payload["ok"] is True
    assert payload["actual"]["found"] is False


def test_expect_window_visible_excludes_minimized(monkeypatch):
    monkeypatch.setattr(server, "window_state", lambda wid: "minimized")
    payload = _payload(server.expect("window", title="Downloads", evidence=False))
    assert payload["ok"] is False
    assert payload["actual"]["state"] == "minimized"


def test_expect_window_title_contains_failure_writes_evidence(monkeypatch):
    monkeypatch.setattr(
        server, "_print_window", lambda wid: Image.new("RGB", (64, 48), "white")
    )
    monkeypatch.setattr(
        server.uia_mod, "tree", lambda *a, **k: {"tree": [{"name": "Downloads"}]}
    )
    payload = _payload(
        server.expect("window", title="Downloads", title_contains="Pictures")
    )
    assert payload["ok"] is False
    assert Path(payload["evidence"]["screenshot"]).exists()
    assert Path(payload["evidence"]["uia"]).exists()
    assert payload["evidence"]["screenshot"].endswith(".png")
    assert payload["evidence"]["uia"].endswith(".json")


def test_expect_window_timeout_waits(monkeypatch):
    calls = {"n": 0}

    def fake_find(title):
        calls["n"] += 1
        return 42 if calls["n"] >= 2 else None

    monkeypatch.setattr(server, "find_window", fake_find)
    payload = _payload(
        server.expect(
            "window", title="Downloads", timeout=0.5, interval=0.02, evidence=False
        )
    )
    assert payload["ok"] is True
    assert calls["n"] >= 2


def test_expect_window_timeout_waits_for_close(monkeypatch):
    calls = {"n": 0}

    def fake_find(title):
        calls["n"] += 1
        return 42 if calls["n"] < 3 else None

    monkeypatch.setattr(server, "find_window", fake_find)
    payload = _payload(
        server.expect(
            "window",
            title="Downloads",
            exists=False,
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert calls["n"] >= 3


def test_expect_dry_run_skips_evidence(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    payload = _payload(
        server.expect("window", title="Downloads", title_contains="Pictures")
    )
    assert payload["ok"] is False
    assert "evidence" not in payload


def test_expect_element_value(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "Downloads"))
    monkeypatch.setattr(
        server.uia_mod,
        "find",
        lambda *a, **k: {
            "found": True,
            "element": {"name": "New folder", "role": "ListItem"},
            "candidates": [],
        },
    )
    monkeypatch.setattr(
        server.uia_mod,
        "value_of",
        lambda *a, **k: {
            "found": True,
            "value": "2026-12-14 10:30",
            "readonly": False,
        },
    )
    payload = _payload(
        server.expect(
            "element",
            hwnd=42,
            name="New folder",
            value="2026-12-14 10:30",
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert payload["actual"]["value"] == "2026-12-14 10:30"


def test_expect_element_value_contains_mismatch(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "Downloads"))
    monkeypatch.setattr(
        server.uia_mod,
        "find",
        lambda *a, **k: {
            "found": True,
            "element": {"name": "Address bar", "role": "Edit"},
            "candidates": [],
        },
    )
    monkeypatch.setattr(
        server.uia_mod,
        "value_of",
        lambda *a, **k: {"found": True, "value": "C:\\Users\\VerNe"},
    )
    payload = _payload(
        server.expect(
            "element",
            hwnd=42,
            name="Address bar",
            value_contains="D:\\",
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["actual"]["value"] == "C:\\Users\\VerNe"


def test_expect_element_missing_reports_candidates(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "Downloads"))
    monkeypatch.setattr(
        server.uia_mod,
        "find",
        lambda *a, **k: {
            "found": False,
            "candidates": [{"name": "Old folder", "role": "ListItem"}],
        },
    )
    payload = _payload(
        server.expect("element", hwnd=42, name="New folder", evidence=False)
    )
    assert payload["ok"] is False
    assert payload["actual"]["candidates"][0]["name"] == "Old folder"


def test_expect_element_missing_window_is_a_failed_assertion(monkeypatch):
    monkeypatch.setattr(
        server,
        "_resolve_window",
        lambda hwnd, title: (_ for _ in ()).throw(ValueError("no window")),
    )
    payload = _payload(server.expect("element", hwnd=42, name="New folder", evidence=False))
    assert payload["ok"] is False
    assert "no window" in payload["actual"]["error"]


def test_expect_region_fingerprint(monkeypatch):
    img = Image.new("RGB", (10, 8), "red")
    monkeypatch.setattr(server.ImageGrab, "grab", lambda *a, **k: img)
    fp = vision.fingerprint(img)
    payload = _payload(
        server.expect(
            "region", x=0, y=0, width=10, height=8, fingerprint=fp, evidence=False
        )
    )
    assert payload["ok"] is True
    assert payload["actual"]["fingerprint"] == fp


def test_expect_region_changed(monkeypatch, tmp_path):
    baseline = Image.new("RGB", (10, 8), "red")
    current = Image.new("RGB", (10, 8), "blue")
    baseline_path = tmp_path / "baseline.png"
    baseline.save(baseline_path)
    monkeypatch.setattr(server.ImageGrab, "grab", lambda *a, **k: current)

    payload = _payload(
        server.expect(
            "region",
            x=0,
            y=0,
            width=10,
            height=8,
            baseline=str(baseline_path),
            changed=True,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert payload["actual"]["changed_pixels"] > 0

    payload = _payload(
        server.expect(
            "region",
            x=0,
            y=0,
            width=10,
            height=8,
            baseline=str(baseline_path),
            changed=False,
            evidence=False,
        )
    )
    assert payload["ok"] is False


def test_expect_process(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_processes",
        lambda: [
            {"pid": 100, "name": "explorer.exe"},
            {"pid": 200, "name": "notepad.exe"},
        ],
    )
    assert _payload(server.expect("process", process="explorer", evidence=False))["ok"] is True
    assert _payload(server.expect("process", process="chrome", evidence=False))["ok"] is False
    assert _payload(server.expect("process", pid=100, evidence=False))["ok"] is True
    assert (
        _payload(server.expect("process", pid=100, running=False, evidence=False))["ok"]
        is False
    )


def test_expect_raise_on_fail():
    with pytest.raises(ToolError):
        server.expect(
            "window",
            title="Downloads",
            title_contains="Pictures",
            evidence=False,
            raise_on_fail=True,
        )


def test_expect_invalid_kind():
    with pytest.raises(ToolError) as exc:
        server.expect("bogus")
    assert "kind must be" in str(exc.value)


def test_expect_region_requires_geometry():
    with pytest.raises(ToolError):
        server.expect("region", x=0, y=0)


def test_expect_changed_requires_baseline():
    with pytest.raises(ToolError):
        server.expect("region", x=0, y=0, width=10, height=8, changed=True)
