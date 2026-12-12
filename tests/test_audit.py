"""Tests for the audit trail: redaction and rotation."""

from __future__ import annotations

import json

import pytest

from wincontrol_mcp import audit as audit_mod


@pytest.fixture()
def logfile(tmp_path, monkeypatch):
    path = tmp_path / "actions.log"
    monkeypatch.setattr(audit_mod, "ACTIONS_LOG", str(path))
    monkeypatch.delenv("WINCONTROL_AUDIT_TEXT", raising=False)
    monkeypatch.delenv("WINCONTROL_AUDIT_MAX_MB", raising=False)
    return path


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_type_text_masked_by_default(logfile):
    audit_mod.audit("type_text", audit_mod.text_payload("hunter2-secret"))
    row = rows(logfile)[0]
    assert row["tool"] == "type_text"
    assert row["len"] == 14
    assert row["redacted"] is True
    assert row["preview"] == "h***t"
    assert "hunter2" not in logfile.read_text(encoding="utf-8")


def test_type_text_full_when_opted_in(logfile, monkeypatch):
    monkeypatch.setenv("WINCONTROL_AUDIT_TEXT", "full")
    audit_mod.audit("type_text", audit_mod.text_payload("hunter2-secret"))
    row = rows(logfile)[0]
    assert row["text"] == "hunter2-secret"
    assert row["redacted"] is False


def test_short_text_preview(logfile):
    for text in ("", "a", "ab"):
        audit_mod.audit("type_text", audit_mod.text_payload(text))
    assert [r["preview"] for r in rows(logfile)] == ["", "*", "**"]


def test_rotation_creates_backups_and_caps_count(logfile, monkeypatch):
    monkeypatch.setenv("WINCONTROL_AUDIT_MAX_MB", "0.001")  # 1 KiB
    for i in range(40):
        audit_mod.audit("click", {"x": i, "y": i, "pad": "x" * 100})
    assert logfile.exists()
    assert logfile.stat().st_size < 2048
    assert logfile.with_name("actions.log.1").exists()
    assert logfile.with_name("actions.log.3").exists()
    assert not logfile.with_name("actions.log.4").exists()


def test_invalid_cap_falls_back(logfile, monkeypatch):
    monkeypatch.setenv("WINCONTROL_AUDIT_MAX_MB", "not-a-number")
    audit_mod.audit("click", {"x": 1})
    assert rows(logfile)[0]["tool"] == "click"


def test_server_type_text_uses_masked_payload(logfile, monkeypatch):
    from wincontrol_mcp import server

    monkeypatch.setattr(server, "input_type_text", lambda text, interval: None)
    server.type_text("hunter2-secret")
    row = rows(logfile)[0]
    assert row["tool"] == "type_text"
    assert row["preview"] == "h***t"
    assert "hunter2" not in logfile.read_text(encoding="utf-8")
