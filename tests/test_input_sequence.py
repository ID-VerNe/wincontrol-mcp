"""send_keys / hold / release / repeat / type_text enter tests (no OS input)."""

from __future__ import annotations

import json

import pytest

from wincontrol_mcp import server


CTX = {
    "target_hwnd": 1,
    "target_title": "test",
    "foreground_hwnd": 1,
    "foreground_title": "test",
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(server, "_input_target", lambda hwnd, title, focus: dict(CTX))
    monkeypatch.setattr(server, "_foreground_info", lambda: (1, "test"))
    monkeypatch.setattr(server, "_audit", lambda *args, **kwargs: None)
    server._HELD_KEYS.clear()
    yield
    server._HELD_KEYS.clear()


def test_send_keys_mixes_combos_text_and_enter(monkeypatch):
    sent = []
    typed = []
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))
    monkeypatch.setattr(server, "input_type_text", lambda text, interval=0.015: typed.append(text))

    result = json.loads(server.send_keys(["ctrl+a", "text:hello+world", "enter"], interval=0))
    assert result["ok"] is True
    assert result["steps"] == 3
    assert typed == ["hello+world"]
    assert len(sent) == 2  # ctrl+a and enter


def test_send_keys_stops_at_first_failure(monkeypatch):
    sent = []
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))

    result = json.loads(server.send_keys(["ctrl+a", "ctrl+notakey", "enter"], interval=0))
    assert result["ok"] is False
    assert result["step"] == 2
    assert result["key"] == "ctrl+notakey"
    assert "unknown key" in result["error"]
    assert result["executed"] == 1
    assert len(sent) == 1


def test_hold_release_and_repeat(monkeypatch):
    sent = []
    monkeypatch.setattr(server, "_send", lambda inputs: sent.append(inputs))

    held = json.loads(server.hold("shift"))
    assert held["ok"] is True
    assert "shift" in held["held_keys"]
    assert len(sent) == 1

    with pytest.raises(Exception, match="already held"):
        server.hold("shift")

    released = json.loads(server.release("shift"))
    assert released["ok"] is True
    assert released["was_held"] is True
    assert released["held_keys"] == []
    assert len(sent) == 2

    repeated = json.loads(server.repeat("tab", n=3, interval=0))
    assert repeated["ok"] is True
    assert repeated["repeats"] == 3
    assert len(sent) == 5


def test_type_text_enter_presses_enter(monkeypatch):
    typed = []
    enters = []
    monkeypatch.setattr(server, "input_type_text", lambda text, interval=0.015: typed.append(text))
    monkeypatch.setattr(server, "input_press_enter", lambda: enters.append(1))

    result = json.loads(server.type_text("hello", enter=True))
    assert result["ok"] is True
    assert result["enter"] is True
    assert typed == ["hello"]
    assert enters == [1]
