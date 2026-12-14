"""Background keyboard: posted WM_KEYDOWN/WM_CHAR/WM_KEYUP, no foreground."""

from __future__ import annotations

import ctypes
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wincontrol_mcp import server
from wincontrol_mcp.win32 import background as bg_mod
from wincontrol_mcp.win32.structures import GUITHREADINFO, WM_CHAR, WM_KEYDOWN, WM_KEYUP


class _Recorder:
    """Captures posted messages, answers focus lookup and root-window queries."""

    def __init__(self, focus_hwnd: int | None = 777, roots: dict | None = None, refuse: bool = False):
        self.calls: list[tuple[int, int, int, int]] = []
        self.focus_hwnd = focus_hwnd
        self.roots = {777: 42, 42: 42} if roots is None else roots
        self.refuse = refuse

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        if self.refuse:
            return 0
        target = int(getattr(hwnd, "value", hwnd) or 0)
        self.calls.append((target, int(msg), int(wparam), int(lparam)))
        return 1

    def GetWindowThreadProcessId(self, hwnd, _ref):
        return 4321

    def GetGUIThreadInfo(self, _tid, ptr):
        if self.focus_hwnd is None:
            return 0
        info = ctypes.cast(ptr, ctypes.POINTER(GUITHREADINFO)).contents
        info.hwndFocus = self.focus_hwnd
        return 1

    def GetAncestor(self, hwnd, _flag):
        target = int(getattr(hwnd, "value", hwnd) or 0)
        return self.roots.get(target, target)

    def MapVirtualKeyW(self, vk, _flag):
        return vk & 0xFF


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(bg_mod, "user32", rec)
    return rec


def test_focus_target_prefers_the_focused_child(recorder):
    assert bg_mod.focus_target(42) == {"hwnd": 777, "target": "focus"}


def test_focus_target_falls_back_when_no_focus(monkeypatch):
    monkeypatch.setattr(bg_mod, "user32", _Recorder(focus_hwnd=None))
    assert bg_mod.focus_target(42) == {
        "hwnd": 42, "target": "window", "reason": "no-focus",
    }


def test_focus_target_ignores_focus_from_another_top_level_window(monkeypatch):
    # One UI thread often owns several top-level windows: typing into whichever
    # happens to have focus would hit a window the caller never named.
    monkeypatch.setattr(bg_mod, "user32", _Recorder(roots={777: 999, 42: 42}))
    assert bg_mod.focus_target(42) == {
        "hwnd": 42, "target": "window", "reason": "focus-elsewhere",
    }


def test_key_posts_one_char_per_utf16_unit(recorder):
    result = bg_mod.key(42, ["text:Hi"])
    assert [c[1] for c in recorder.calls] == [WM_CHAR, WM_CHAR]
    assert [c[2] for c in recorder.calls] == [ord("H"), ord("i")]
    assert all(c[0] == 777 for c in recorder.calls)
    assert result["chars"] == 2 and result["keydowns"] == 0


def test_key_splits_surrogate_pairs(recorder):
    bg_mod.key(42, ["text:\U0001F600"])
    assert len(recorder.calls) == 2
    assert recorder.calls[0][2] >= 0xD800 and recorder.calls[1][2] >= 0xDC00


def test_key_treats_unknown_words_and_plus_as_text(recorder):
    # Not a key name => literal text. A bare "+" types here (keys(action="send")
    # raises "empty key combo"); a single printable char is text by definition.
    bg_mod.key(42, ["hello", "+"])
    assert [c[1] for c in recorder.calls] == [WM_CHAR] * 6


def test_key_posts_enter_as_down_up_without_a_duplicate_char(recorder):
    # WM_KEYDOWN alone is translated by the target's loop; posting WM_CHAR too
    # made one Enter produce "\n\n" on probe.py.
    result = bg_mod.key(42, ["enter"])
    assert [(c[1], c[2]) for c in recorder.calls] == [
        (WM_KEYDOWN, 0x0D),
        (WM_KEYUP, 0x0D),
    ]
    assert recorder.calls[0][3] & 1 == 1  # repeat count 1
    assert recorder.calls[-1][3] & 0xC0000000 == 0xC0000000  # transition
    assert result["keys"] == ["enter"]
    assert result["chars"] == 0


def test_key_rejects_modifier_combos(recorder):
    with pytest.raises(ValueError, match="modifier combos"):
        bg_mod.key(42, ["ctrl+a"])
    assert recorder.calls == []


def test_key_reports_refused_posts(monkeypatch):
    # Refused messages must not be counted as delivered, or the tool could
    # claim "posted 2 chars" while the target dropped both.
    rec = _Recorder(refuse=True)
    monkeypatch.setattr(bg_mod, "user32", rec)
    result = bg_mod.key(42, ["text:hi"])
    assert result["failed"] == 2
    assert result["chars"] == 0


def test_key_warns_when_posting_to_the_frame(monkeypatch):
    monkeypatch.setattr(bg_mod, "user32", _Recorder(focus_hwnd=None))
    result = bg_mod.key(42, ["enter"])
    assert result["target"] == "window"
    assert "no focused control" in result["warning"]
    assert "posted to the frame" in result["warning"]


def test_key_says_when_focus_belongs_to_another_window(monkeypatch):
    monkeypatch.setattr(bg_mod, "user32", _Recorder(roots={777: 999, 42: 42}))
    result = bg_mod.key(42, ["enter"])
    assert result["target"] == "window"
    assert "another top-level window" in result["warning"]


def test_plan_masks_text_and_keeps_key_names():
    planned = bg_mod.plan(["text:secret", "enter", "x"])
    assert planned["text"] == "secretx"
    assert planned["keys"] == ["enter"]


def _server_fixture(monkeypatch):
    monkeypatch.setattr(server, "_resolve_window", lambda hwnd, title: (42, "Downloads"))
    injected = []
    monkeypatch.setattr(
        server, "_ensure_injectable", lambda wid, context="": injected.append(wid)
    )
    monkeypatch.delenv("WINCONTROL_DRY_RUN", raising=False)
    audits = []
    monkeypatch.setattr(server, "_audit", lambda tool, payload: audits.append((tool, payload)))
    return injected, audits


def test_background_key_dispatches_to_the_window(monkeypatch, recorder):
    injected, audits = _server_fixture(monkeypatch)
    text = server.background("key", hwnd=42, keys=["text:abc", "enter"])
    assert "posted" in text
    assert injected == [42]  # UIPI guard still consulted
    assert recorder.calls[0][0] == 777
    assert audits[0][0] == "bg_key"
    assert audits[0][1]["chars"] == 3  # a b c; enter is a keydown, not a char
    # Typed text is masked in the audit unless WINCONTROL_AUDIT_TEXT=full.
    assert audits[0][1]["len"] == 3
    assert "abc" not in json.dumps(audits[0][1], ensure_ascii=False)


def test_background_key_dry_run_masks_text_and_posts_nothing(monkeypatch, recorder):
    _server_fixture(monkeypatch)
    monkeypatch.setenv("WINCONTROL_DRY_RUN", "1")
    captured = []
    monkeypatch.setattr(server, "_audit", lambda tool, payload: captured.append(payload))
    payload = json.loads(
        server.background("key", hwnd=42, keys=["text:MySecret2026", "enter"])
    )
    assert payload["dry_run"] is True
    assert recorder.calls == []
    logged = json.dumps(captured, ensure_ascii=False)
    assert "MySecret2026" not in logged
    assert captured[0]["len"] == len("MySecret2026")


def test_background_key_requires_keys(monkeypatch):
    with pytest.raises(ToolError, match="requires keys"):
        server.background("key", hwnd=42, keys="")
