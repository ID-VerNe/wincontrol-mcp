"""expect(): read-only assertions, with a screenshot/UIA bundle on failure."""

from __future__ import annotations

import json
import os
import time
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
    monkeypatch.setattr(server, "virtual_screen", lambda: (0, 0, 1920, 1080))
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
    shot = Path(payload["evidence"]["screenshot"])
    uia_path = Path(payload["evidence"]["uia"])
    assert shot.exists() and uia_path.exists()
    # One failure, one timestamp: both files belong to the same evidence set.
    assert uia_path.stem == shot.stem + "_uia"
    assert shot.suffix == ".png" and uia_path.suffix == ".json"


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


def test_expect_window_timeout_polls_title_not_just_existence(monkeypatch):
    # The window exists immediately; only the title settles later. A predicate
    # that stopped at "window found" would report ok=false on the first probe.
    titles = {"n": 0}

    def fake_title(wid):
        titles["n"] += 1
        return "Downloads" if titles["n"] < 3 else "Downloads - Renamed"

    monkeypatch.setattr(server, "window_title", fake_title)
    payload = _payload(
        server.expect(
            "window",
            title="Downloads",
            title_contains="Renamed",
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert titles["n"] >= 3
    assert "Renamed" in payload["actual"]["title"]


def test_expect_window_timeout_polls_state(monkeypatch):
    states = {"n": 0}

    def fake_state(wid):
        states["n"] += 1
        return "minimized" if states["n"] < 3 else "normal"

    monkeypatch.setattr(server, "window_state", fake_state)
    payload = _payload(
        server.expect(
            "window",
            title="Downloads",
            state="normal",
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert states["n"] >= 3


def test_expect_dry_run_skips_evidence(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    payload = _payload(
        server.expect("window", title="Downloads", title_contains="Pictures")
    )
    assert payload["ok"] is False
    assert "evidence" not in payload


def test_expect_rejects_hwnd_and_title_together():
    with pytest.raises(ToolError, match="either hwnd or title"):
        server.expect("window", hwnd=42, title="Downloads", evidence=False)


def _element_reader(monkeypatch, reads):
    """Feed successive read_element() results; the last one repeats."""
    state = {"n": 0}

    def fake_read(*args, **kwargs):
        index = min(state["n"], len(reads) - 1)
        state["n"] += 1
        return reads[index]

    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title, explain=True: (42, "Downloads"))
    monkeypatch.setattr(server.uia_mod, "read_element", fake_read)
    return state


def _found(value=None, name="New folder", value_error=None):
    return {
        "found": True,
        "element": {"name": name, "role": "ListItem"},
        "candidates": [],
        "value": value,
        "value_error": value_error,
        "stats": {},
    }


def _missing(candidates=None):
    return {
        "found": False,
        "element": None,
        "candidates": candidates or [],
        "error": "no visible element",
        "stats": {},
    }


def test_expect_element_value(monkeypatch):
    _element_reader(monkeypatch, [_found("2026-12-14 10:30")])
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
    _element_reader(monkeypatch, [_found("C:\\Users\\VerNe", name="Address bar")])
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


def test_expect_element_timeout_waits_for_value(monkeypatch):
    # Element appears at once, but its value only settles on the third read.
    _element_reader(monkeypatch, [_found(""), _found("re"), _found("renamed folder")])
    payload = _payload(
        server.expect(
            "element",
            hwnd=42,
            name="New folder",
            value="renamed folder",
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert payload["actual"]["value"] == "renamed folder"


def test_expect_element_timeout_waits_for_disappearance(monkeypatch):
    _element_reader(monkeypatch, [_found("x"), _missing()])
    payload = _payload(
        server.expect(
            "element",
            hwnd=42,
            name="New folder",
            exists=False,
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True


def test_expect_element_reports_value_error(monkeypatch):
    _element_reader(
        monkeypatch, [_found(None, value_error="control has no ValuePattern")]
    )
    payload = _payload(
        server.expect("element", hwnd=42, name="New folder", value="x", evidence=False)
    )
    assert payload["ok"] is False
    assert payload["actual"]["value_error"] == "control has no ValuePattern"


def test_expect_element_missing_reports_candidates(monkeypatch):
    _element_reader(monkeypatch, [_missing([{"name": "Old folder", "role": "ListItem"}])])
    payload = _payload(
        server.expect("element", hwnd=42, name="New folder", evidence=False)
    )
    assert payload["ok"] is False
    assert payload["actual"]["candidates"][0]["name"] == "Old folder"


def test_expect_element_missing_window_is_a_failed_assertion(monkeypatch):
    monkeypatch.setattr(
        server,
        "_resolve_window",
        lambda hwnd, title, explain=True: (_ for _ in ()).throw(ValueError("no window")),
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


def test_expect_region_corrupt_baseline_is_a_parameter_error(monkeypatch, tmp_path):
    # "Cannot compare" must not be reported as "the region changed": a bad
    # baseline is a caller mistake, so it raises instead of returning ok=false.
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png")
    monkeypatch.setattr(
        server.ImageGrab, "grab", lambda *a, **k: Image.new("RGB", (10, 8), "red")
    )
    with pytest.raises(ToolError, match="baseline is unusable"):
        server.expect(
            "region", x=0, y=0, width=10, height=8, baseline=str(bad), evidence=False
        )


def test_expect_region_missing_baseline_path_is_a_parameter_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        server.ImageGrab, "grab", lambda *a, **k: Image.new("RGB", (10, 8), "red")
    )
    with pytest.raises(ToolError, match="baseline is unusable"):
        server.expect(
            "region",
            x=0,
            y=0,
            width=10,
            height=8,
            baseline=str(tmp_path / "no-such-baseline.png"),
            evidence=False,
        )


@pytest.mark.parametrize("width,height", [(0, 8), (10, 0), (-5, 8), (10, -8)])
def test_expect_region_rejects_non_positive_geometry(width, height):
    with pytest.raises(ToolError, match="width/height must be > 0"):
        server.expect("region", x=0, y=0, width=width, height=height)


def test_expect_region_rejects_bbox_outside_desktop():
    with pytest.raises(ToolError, match="outside the virtual desktop"):
        server.expect(
            "region", x=1900, y=0, width=100, height=10, fingerprint="deadbeef"
        )


def test_expect_region_requires_a_criterion():
    with pytest.raises(ToolError, match="baseline or fingerprint"):
        server.expect("region", x=0, y=0, width=10, height=8)


def test_expect_region_requires_geometry():
    with pytest.raises(ToolError):
        server.expect("region", x=0, y=0)


def test_expect_changed_requires_baseline():
    with pytest.raises(ToolError):
        server.expect("region", x=0, y=0, width=10, height=8, changed=True)


def test_expect_process(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_processes",
        lambda: (
            [
                {"pid": 100, "name": "explorer.exe"},
                {"pid": 200, "name": "notepad.exe"},
            ],
            None,
        ),
    )
    assert _payload(server.expect("process", process="explorer", evidence=False))["ok"] is True
    assert _payload(server.expect("process", process="chrome", evidence=False))["ok"] is False
    assert _payload(server.expect("process", pid=100, evidence=False))["ok"] is True
    assert (
        _payload(server.expect("process", pid=100, running=False, evidence=False))["ok"]
        is False
    )


def test_expect_process_enumeration_failure_is_undecidable(monkeypatch):
    monkeypatch.setattr(
        server, "_list_processes", lambda: ([], "TimeoutExpired: tasklist hung")
    )
    payload = _payload(server.expect("process", process="explorer", evidence=False))
    assert payload["ok"] is False
    assert payload["actual"]["decidable"] is False
    assert payload["actual"]["found"] is None
    assert "tasklist hung" in payload["actual"]["enumeration_error"]


def test_expect_process_enumeration_failure_is_not_masked_by_running_false(monkeypatch):
    monkeypatch.setattr(server, "_list_processes", lambda: ([], "tasklist missing"))
    payload = _payload(
        server.expect("process", process="explorer", running=False, evidence=False)
    )
    assert payload["ok"] is False
    assert payload["actual"]["decidable"] is False


def test_expect_process_timeout_polls(monkeypatch):
    calls = {"n": 0}

    def fake_list():
        calls["n"] += 1
        rows = [] if calls["n"] < 3 else [{"pid": 100, "name": "explorer.exe"}]
        return rows, None

    monkeypatch.setattr(server, "_list_processes", fake_list)
    payload = _payload(
        server.expect(
            "process", process="explorer", timeout=0.5, interval=0.02, evidence=False
        )
    )
    assert payload["ok"] is True
    assert calls["n"] >= 3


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


def test_evidence_prune_keeps_newest(monkeypatch, tmp_path):
    directory = tmp_path / "evidence"
    directory.mkdir()
    monkeypatch.setattr(server, "EVIDENCE_DIR", str(directory))
    for index in range(6):
        path = directory / f"{index}.png"
        path.write_bytes(b"x")
        # Explicit mtimes: Windows mtime granularity would tie all six writes.
        os.utime(path, (1_000_000 + index, 1_000_000 + index))
    server._prune_evidence(keep=2)
    assert sorted(p.name for p in directory.iterdir()) == ["4.png", "5.png"]


def test_evidence_prune_deletes_a_set_as_a_whole(monkeypatch, tmp_path):
    # A PNG whose UIA JSON was pruned separately would leave a dead path in
    # the tool result, so sets must go together.
    directory = tmp_path / "evidence"
    directory.mkdir()
    monkeypatch.setattr(server, "EVIDENCE_DIR", str(directory))
    for index in range(3):
        base = directory / f"20261214_14050{index}_100_window"
        png = base.with_suffix(".png")
        uia = directory / f"{base.name}_uia.json"
        png.write_bytes(b"x")
        uia.write_text("{}", encoding="utf-8")
        for path in (png, uia):
            os.utime(path, (1_000_000 + index, 1_000_000 + index))
    server._prune_evidence(keep=1)
    assert sorted(p.name for p in directory.iterdir()) == [
        "20261214_140502_100_window.png",
        "20261214_140502_100_window_uia.json",
    ]


def test_evidence_keep_env_is_parsed_leniently(monkeypatch):
    # A malformed override must not take the whole server down at import.
    monkeypatch.setenv("WINCONTROL_EVIDENCE_KEEP", "not-a-number")
    assert server._env_int("WINCONTROL_EVIDENCE_KEEP", 200, 10) == 200
    monkeypatch.setenv("WINCONTROL_EVIDENCE_KEEP", "3")
    assert server._env_int("WINCONTROL_EVIDENCE_KEEP", 200, 10) == 10
    monkeypatch.setenv("WINCONTROL_EVIDENCE_KEEP", " 42 ")
    assert server._env_int("WINCONTROL_EVIDENCE_KEEP", 200, 10) == 42


def test_expect_region_rejects_fingerprint_with_baseline(tmp_path):
    baseline = tmp_path / "baseline.png"
    Image.new("RGB", (10, 8), "red").save(baseline)
    with pytest.raises(ToolError, match="either fingerprint"):
        server.expect(
            "region",
            x=0,
            y=0,
            width=10,
            height=8,
            baseline=str(baseline),
            fingerprint="deadbeef",
        )


def test_expect_element_waits_for_window_to_appear(monkeypatch):
    # The dialog has not been created yet: an absent window must be waited for,
    # not turned into an immediate ok=false (the whole point of "click OK on
    # the dialog that is about to open").
    calls = {"n": 0}

    def fake_resolve(hwnd, title, explain=True):
        calls["n"] += 1
        if calls["n"] < 3:
            err = ValueError(f"no visible window matching {title!r}")
            err.absent = True
            raise err
        return 42, "Dialog"

    monkeypatch.setattr(server, "_resolve_window", fake_resolve)
    monkeypatch.setattr(server.uia_mod, "read_element", lambda *a, **k: _found(""))
    payload = _payload(
        server.expect(
            "element",
            title="Dialog",
            name="OK",
            timeout=0.5,
            interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is True
    assert calls["n"] >= 3


def test_expect_element_absent_window_still_honors_timeout(monkeypatch):
    err = ValueError("no visible window matching 'Dialog'")
    err.absent = True
    monkeypatch.setattr(
        server, "_resolve_window", lambda hwnd, title, explain=True: (_ for _ in ()).throw(err)
    )
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.4, interval=0.02, evidence=False
        )
    )
    assert payload["ok"] is False
    assert payload["actual"]["decidable"] is True
    assert payload["elapsed_s"] >= 0.35


def test_expect_element_absent_window_satisfies_exists_false(monkeypatch):
    err = ValueError("no visible window matching 'Dialog'")
    err.absent = True
    monkeypatch.setattr(
        server, "_resolve_window", lambda hwnd, title, explain=True: (_ for _ in ()).throw(err)
    )
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", exists=False, timeout=5, evidence=False
        )
    )
    assert payload["ok"] is True
    assert payload["actual"]["decidable"] is True
    assert payload["elapsed_s"] < 1


def test_expect_element_lookup_failure_is_undecidable(monkeypatch):
    # A failing lookup is not evidence of absence: exists=False must not pass.
    monkeypatch.setattr(
        server,
        "_resolve_window",
        lambda hwnd, title, explain=True: (_ for _ in ()).throw(RuntimeError("com broke")),
    )
    payload = _payload(
        server.expect("element", title="Dialog", name="OK", exists=False, evidence=False)
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert "com broke" in payload["actual"]["error"]


def test_expect_element_uia_failure_is_undecidable(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title, explain=True: (42, "Downloads"))
    monkeypatch.setattr(
        server.uia_mod,
        "read_element",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("uia died")),
    )
    payload = _payload(
        server.expect("element", hwnd=42, name="OK", exists=False, evidence=False)
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert "uia died" in payload["actual"]["error"]


def test_expect_window_lookup_error_is_undecidable(monkeypatch):
    monkeypatch.setattr(
        server,
        "find_window",
        lambda title: (_ for _ in ()).throw(RuntimeError("enum failed")),
    )
    payload = _payload(server.expect("window", title="Nope", exists=False, evidence=False))
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert "enum failed" in payload["actual"]["error"]


def test_expect_window_state_error_is_undecidable(monkeypatch):
    monkeypatch.setattr(
        server,
        "window_state",
        lambda wid: (_ for _ in ()).throw(RuntimeError("no state")),
    )
    payload = _payload(server.expect("window", title="Downloads", evidence=False))
    assert payload["ok"] is False
    assert payload["decidable"] is False


def test_expect_process_enumeration_retries_then_gives_up(monkeypatch):
    calls = {"n": 0}

    def fake_list():
        calls["n"] += 1
        return [], "tasklist exited 1"

    monkeypatch.setattr(server, "_list_processes", fake_list)
    payload = _payload(
        server.expect(
            "process", process="explorer", timeout=30, interval=0.02, evidence=False
        )
    )
    assert payload["ok"] is False
    assert payload["actual"]["decidable"] is False
    # Bounded retries: a broken enumeration must not spawn tasklist for 30s.
    assert calls["n"] == server._PROBE_ATTEMPTS
    assert payload["elapsed_s"] < 1


def _fake_run(returncode=0, stdout="", stderr=""):
    from types import SimpleNamespace

    return lambda *a, **k: SimpleNamespace(
        returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_list_processes_reports_nonzero_exit(monkeypatch):
    monkeypatch.setattr(
        server.subprocess, "run", _fake_run(1, "", "access denied")
    )
    rows, error = server._list_processes()
    assert rows == []
    assert "exited 1" in error and "access denied" in error


def test_list_processes_reports_empty_output(monkeypatch):
    monkeypatch.setattr(server.subprocess, "run", _fake_run(0, "\r\n", ""))
    rows, error = server._list_processes()
    assert rows == []
    assert "no rows" in error


def test_list_processes_reports_timeout(monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("tasklist", 10)

    monkeypatch.setattr(server.subprocess, "run", boom)
    rows, error = server._list_processes()
    assert rows == []
    assert "TimeoutExpired" in error


def test_list_processes_parses_csv_rows(monkeypatch):
    stdout = (
        '"explorer.exe","1234","Running","Console","1","40,000 K"\r\n'
        '"notepad.exe","567","Running","Console","1","2,000 K"\r\n'
    )
    monkeypatch.setattr(server.subprocess, "run", _fake_run(0, stdout, ""))
    rows, error = server._list_processes()
    assert error is None
    assert rows == [
        {"pid": 1234, "name": "explorer.exe"},
        {"pid": 567, "name": "notepad.exe"},
    ]


def test_expect_window_undecidable_retries_are_bounded(monkeypatch):
    # Same policy as element/process: retry a few times, then say "cannot
    # decide" instead of burning the caller's whole timeout.
    calls = {"n": 0}

    def boom(title):
        calls["n"] += 1
        raise RuntimeError("enum failed")

    monkeypatch.setattr(server, "find_window", boom)
    payload = _payload(
        server.expect(
            "window", title="Nope", exists=False, timeout=5, interval=0.05, evidence=False
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert calls["n"] == server._PROBE_ATTEMPTS
    assert payload["elapsed_s"] < 1


def test_expect_element_undecidable_retries_are_bounded(monkeypatch):
    calls = {"n": 0}

    def boom(hwnd, title, explain=True):
        calls["n"] += 1
        raise RuntimeError("com broke")

    monkeypatch.setattr(server, "_resolve_window", boom)
    payload = _payload(
        server.expect(
            "element", title="Nope", name="OK", exists=False, timeout=5, interval=0.05,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert calls["n"] == server._PROBE_ATTEMPTS
    assert payload["elapsed_s"] < 1


def test_expect_element_absent_window_note_keeps_closest_candidates(monkeypatch):
    # The polling probes must not score candidates every tick (the expensive
    # part), but the probe that gives up still reports the closest matches.
    monkeypatch.setattr(server, "find_window", lambda title: None)
    calls = {"n": 0}

    def fake_candidates(needle):
        calls["n"] += 1
        return [{"title": "Downloads", "hwnd": 42, "pid": 100, "state": "normal"}]

    monkeypatch.setattr(server, "window_candidates", fake_candidates)
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.4, interval=0.02, evidence=False
        )
    )
    assert payload["ok"] is False
    assert "closest" in payload["actual"]["note"]
    assert "Downloads" in payload["actual"]["note"]
    assert calls["n"] == 1


@pytest.mark.parametrize("kind", ["window", "element"])
def test_expect_missing_target_is_a_parameter_error(kind):
    with pytest.raises(ToolError, match="needs hwnd or title"):
        server.expect(kind, name="OK", evidence=False)


def test_evidence_base_groups_future_uia_kind(tmp_path):
    png = server._evidence_base(str(tmp_path / "20261214_140500_100_uia.png"))
    jsn = server._evidence_base(str(tmp_path / "20261214_140500_100_uia_uia.json"))
    assert png == jsn == str(tmp_path / "20261214_140500_100_uia")


def test_poll_sleep_never_exceeds_deadline():
    start = time.monotonic()
    server._poll_sleep(1.0, start + 0.05)
    assert time.monotonic() - start < 0.3
    # Deadline already passed: no sleep at all.
    start = time.monotonic()
    server._poll_sleep(1.0, start - 1)
    assert time.monotonic() - start < 0.05


def test_expect_polling_does_not_overshoot_timeout(monkeypatch):
    # timeout=0.1 with interval=1.0 must not run for a full second: the
    # reported elapsed_s has to stay inside the requested bound.
    err = ValueError("no visible window matching 'Dialog'")
    err.absent = True
    monkeypatch.setattr(
        server, "_resolve_window", lambda hwnd, title, explain=True: (_ for _ in ()).throw(err)
    )
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.1, interval=1.0, evidence=False
        )
    )
    assert payload["ok"] is False
    assert payload["elapsed_s"] < 0.3


# --- issue #30: the give-up probe decides, it is not just a note factory ---


def _absent_until_explain(monkeypatch, final):
    """Polling probes report absence; only the explain=True probe is scripted.

    ``_probe_window(hwnd, title)`` polls with explain=False, so explain=True
    is exactly the give-up probe and can be scripted on its own.
    """
    calls = {"polled": 0, "explain": 0}

    def fake_resolve(hwnd, title, explain=False):
        if explain:
            calls["explain"] += 1
            if isinstance(final, Exception):
                raise final
            return final
        calls["polled"] += 1
        err = ValueError("no visible window matching 'Dialog'")
        err.absent = True
        raise err

    monkeypatch.setattr(server, "_resolve_window", fake_resolve)
    return calls


def test_expect_element_window_appearing_on_giveup_probe_is_judged(monkeypatch):
    # The window surfaces exactly on the last probe: reporting "no visible
    # window" would be a lie, and the element is actually there.
    calls = _absent_until_explain(monkeypatch, (42, "Dialog"))
    monkeypatch.setattr(server.uia_mod, "read_element", lambda *a, **k: _found(""))
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.05, interval=0.02,
            evidence=False,
        )
    )
    assert calls["explain"] == 1
    assert payload["ok"] is True
    assert payload["actual"]["hwnd"] == 42
    assert payload["actual"]["window"] == "Dialog"
    assert "give-up probe" in payload["actual"]["note"]


def test_expect_element_window_appeared_but_element_missing_says_so(monkeypatch):
    _absent_until_explain(monkeypatch, (42, "Dialog"))
    monkeypatch.setattr(server.uia_mod, "read_element", lambda *a, **k: _missing())
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.05, interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is True
    assert payload["actual"]["found"] is False
    assert "no visible window" not in payload["actual"]["note"]
    assert "give-up probe" in payload["actual"]["note"]


def test_expect_element_giveup_probe_failure_is_undecidable(monkeypatch):
    # The final probe threw: "could not look" must not be reported as the
    # decidable absence the old note implied.
    _absent_until_explain(monkeypatch, RuntimeError("com broke"))
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.05, interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert payload["actual"]["found"] is None
    assert "com broke" in payload["actual"]["error"]


def test_expect_element_giveup_probe_window_but_read_fails(monkeypatch):
    # present=True on the give-up probe, but the UIA read itself fails: the
    # note must say the read failed, and the result stays undecidable.
    _absent_until_explain(monkeypatch, (42, "Dialog"))
    monkeypatch.setattr(
        server.uia_mod,
        "read_element",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("uia died")),
    )
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.05, interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert "element read failed" in payload["actual"]["note"]
    assert "uia died" in payload["actual"]["error"]


def test_expect_element_uia_failure_does_not_retry(monkeypatch):
    # A failed UIA read is not a transient window lookup: fail fast, one read.
    monkeypatch.setattr(
        server, "_resolve_window", lambda hwnd, title, explain=True: (42, "Downloads")
    )
    reads = {"n": 0}

    def boom(*args, **kwargs):
        reads["n"] += 1
        raise RuntimeError("uia died")

    monkeypatch.setattr(server.uia_mod, "read_element", boom)
    payload = _payload(
        server.expect(
            "element", hwnd=42, name="OK", timeout=5, interval=0.02,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    assert payload["decidable"] is False
    assert reads["n"] == 1
    assert payload["elapsed_s"] < 1


# --- issue #29: timeout bounds polling, not a one-probe budget ---


def test_poll_sleep_returns_the_requested_sleep():
    start = time.monotonic()
    slept = server._poll_sleep(0.05, start + 1)
    assert slept == pytest.approx(0.05)
    assert time.monotonic() - start >= 0.04
    assert server._poll_sleep(1.0, time.monotonic() - 1) == 0.0


def test_expect_payload_splits_probe_time_from_sleep(monkeypatch):
    _element_reader(monkeypatch, [_found("")])
    payload = _payload(
        server.expect("element", hwnd=42, name="New folder", evidence=False)
    )
    assert payload["ok"] is True
    assert payload["polls"] == 1
    assert payload["sleep_s"] == 0
    assert payload["probe_s"] >= 0
    assert payload["elapsed_s"] >= payload["sleep_s"]


def test_expect_sleep_stays_inside_timeout_while_probe_is_separate(monkeypatch):
    err = ValueError("no visible window matching 'Dialog'")
    err.absent = True
    monkeypatch.setattr(
        server, "_resolve_window", lambda hwnd, title, explain=True: (_ for _ in ()).throw(err)
    )
    payload = _payload(
        server.expect(
            "element", title="Dialog", name="OK", timeout=0.1, interval=1.0,
            evidence=False,
        )
    )
    assert payload["ok"] is False
    # interval=1.0 is clamped to the remaining deadline: sleep never overshoots.
    assert 0 <= payload["sleep_s"] <= 0.12
    assert payload["probe_s"] >= 0
    assert payload["polls"] >= 2
