"""UIPI integrity detection and elevated relaunch tests (no UAC prompt)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from wincontrol_mcp import server
from wincontrol_mcp.win32.process import can_inject, integrity_name


MEDIUM = {"rid": 0x2000, "name": "medium"}
HIGH = {"rid": 0x3000, "name": "high"}


@pytest.fixture
def levels(monkeypatch):
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(server, "current_integrity", lambda: dict(MEDIUM))
    monkeypatch.setattr(server, "process_integrity", lambda pid: dict(HIGH))


def test_higher_integrity_target_is_rejected(levels):
    with pytest.raises(Exception, match="UIPI blocks input"):
        server._ensure_injectable(7)


def test_same_or_lower_integrity_target_is_allowed(monkeypatch):
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(server, "current_integrity", lambda: dict(HIGH))
    monkeypatch.setattr(server, "process_integrity", lambda pid: dict(MEDIUM))
    server._ensure_injectable(7)


def test_unknown_integrity_does_not_block(monkeypatch):
    monkeypatch.setattr(server, "window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(server, "current_integrity", lambda: None)
    monkeypatch.setattr(server, "process_integrity", lambda pid: None)
    server._ensure_injectable(7)


def test_type_text_fails_before_focus_for_high_integrity(levels, monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (7, "Admin Notepad"))
    monkeypatch.setattr(server, "_foreground_info", lambda: (1, "Chrome"))
    monkeypatch.setattr(server, "show_window", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not touch the window")
    ))

    with pytest.raises(Exception, match="UIPI blocks input") as exc:
        server.type_text("hello", hwnd=7)
    assert "high integrity" in str(exc.value)
    assert "relaunch_elevated" in str(exc.value)


def test_integrity_helpers():
    assert integrity_name(0x0000) == "untrusted"
    assert integrity_name(0x1000) == "low"
    assert integrity_name(0x2000) == "medium"
    assert integrity_name(0x3000) == "high"
    assert integrity_name(0x4000) == "system"
    assert integrity_name(0x5000) == "protected"
    assert can_inject(HIGH, HIGH) is True
    assert can_inject(HIGH, MEDIUM) is False
    assert can_inject(None, MEDIUM) is None


def test_system_info_routes_relaunch_action(monkeypatch):
    monkeypatch.setattr(server, "relaunch_elevated", lambda: "relaunched")
    assert server.system_info("relaunch_elevated") == "relaunched"
    assert server.system_info("relaunch") == "relaunched"
    with pytest.raises(Exception, match="action must be info"):
        server.system_info("bogus")


def test_relaunch_preserves_original_arguments(monkeypatch):
    calls = []
    monkeypatch.setattr(server.sys, "orig_argv", [
        r"C:\Python\python.exe", "-m", "wincontrol_mcp.server", "--host", "stdio",
    ])
    monkeypatch.setattr(server, "is_elevated", lambda: False)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(
        server, "shell32",
        SimpleNamespace(ShellExecuteW=lambda *args: calls.append(args) or 33),
    )

    result = json.loads(server.relaunch_elevated())

    assert result["ok"] is True
    assert result["launched"] is True
    assert "wincontrol_mcp.server --host stdio" in result["command"]
    assert len(calls) == 1
    operation, executable, params = calls[0][1:4]
    assert operation == "runas"
    assert executable == server.sys.executable
    assert params == "-m wincontrol_mcp.server --host stdio"


def test_relaunch_replaces_stdin_mode_with_module_command(monkeypatch):
    monkeypatch.setattr(server.sys, "orig_argv", [r"C:\Python\python.exe", "-"])
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "is_elevated", lambda: True)

    result = json.loads(server.relaunch_elevated())

    assert "-m wincontrol_mcp.server" in result["command"]
    assert not result["command"].endswith(" -")


def test_relaunch_dry_run_does_not_ask_uac(monkeypatch):
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    monkeypatch.setattr(server.sys, "orig_argv", [
        r"C:\Python\python.exe", "-m", "wincontrol_mcp.server",
    ])
    monkeypatch.setattr(server, "is_elevated", lambda: False)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(
        server, "shell32",
        SimpleNamespace(ShellExecuteW=lambda *a: (_ for _ in ()).throw(
            AssertionError("UAC must not be invoked in dry-run")
        )),
    )

    result = json.loads(server.relaunch_elevated())

    assert result["dry_run"] is True
    assert result["action"] == "relaunch_elevated"
    assert "-m wincontrol_mcp.server" in result["command"]


def test_relaunch_when_already_elevated_skips_uac(monkeypatch):
    monkeypatch.delenv("WINCONTROL_DRY_RUN", raising=False)
    monkeypatch.setattr(server.sys, "orig_argv", [
        r"C:\Python\python.exe", "-m", "wincontrol_mcp.server",
    ])
    monkeypatch.setattr(server, "is_elevated", lambda: True)
    monkeypatch.setattr(
        server, "shell32",
        SimpleNamespace(ShellExecuteW=lambda *a: (_ for _ in ()).throw(
            AssertionError("already elevated must not relaunch")
        )),
    )

    result = json.loads(server.relaunch_elevated())

    assert result["ok"] is True
    assert result["already_elevated"] is True
    assert result["launched"] is False


def test_relaunch_reports_uac_cancel(monkeypatch):
    monkeypatch.delenv("WINCONTROL_DRY_RUN", raising=False)
    monkeypatch.setattr(server.sys, "orig_argv", [
        r"C:\Python\python.exe", "-m", "wincontrol_mcp.server",
    ])
    monkeypatch.setattr(server, "is_elevated", lambda: False)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "shell32", SimpleNamespace(ShellExecuteW=lambda *a: 5))

    result = json.loads(server.relaunch_elevated())

    assert result["ok"] is False
    assert result["return_code"] == 5
    assert "cancelled" in result["note"]
