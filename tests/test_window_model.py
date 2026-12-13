"""Pure helpers behind window_list: dedup, z-order and logical rects."""

from __future__ import annotations

from wincontrol_mcp.win32.window import dedup_windows, scale_rect


def row(hwnd, pid, rect, cls="Chrome_WidgetWin_1", title="tab", state="normal"):
    return {
        "hwnd": hwnd,
        "title": title,
        "pid": pid,
        "class": cls,
        "state": state,
        "rect": list(rect),
        "rect_logical": list(rect),
        "z": hwnd,
        "foreground": False,
        "siblings": [],
    }


def test_dedup_keeps_frontmost_and_records_siblings():
    rows = [
        row(1, 10, (0, 0, 100, 100)),
        row(2, 10, (0, 0, 100, 100)),
        row(3, 11, (0, 0, 50, 50), cls="Notepad"),
    ]
    out = dedup_windows(rows)
    assert [r["hwnd"] for r in out] == [1, 3]
    assert out[0]["siblings"] == [2]


def test_dedup_collapses_offscreen_minimized_per_pid_class():
    sentinel = (-32000, -32000, -31801, -31966)
    rows = [
        row(1, 10, sentinel, state="minimized"),
        row(2, 10, sentinel, state="minimized"),
        row(3, 11, sentinel, state="minimized"),
    ]
    out = dedup_windows(rows)
    assert [r["hwnd"] for r in out] == [1, 3]
    assert out[0]["siblings"] == [2]


def test_dedup_keeps_same_pid_on_different_monitors():
    rows = [
        row(1, 10, (0, 0, 1280, 800)),
        row(2, 10, (2560, 0, 3840, 800)),
    ]
    assert [r["hwnd"] for r in dedup_windows(rows)] == [1, 2]


def test_scale_rect_matches_unaware_probe_values():
    # The exact numbers from issue #2: unaware tools report physical / 1.25.
    assert scale_rect((2551, -9, 5129, 1389), 1.25) == (2041, -7, 4103, 1111)


def test_scale_rect_identity():
    assert scale_rect((10, 20, 30, 40), 1.0) == (10, 20, 30, 40)


def test_show_window_without_activation_uses_the_noactivate_flag(monkeypatch):
    """Restoring for a pattern action must not hand the foreground to the target."""
    from wincontrol_mcp.win32 import structures, window as win32_window

    calls = []
    monkeypatch.setattr(
        win32_window.user32, "ShowWindow", lambda hwnd, flag: calls.append(flag) or True
    )

    win32_window.show_window(1234, restore=True, activate=False)
    win32_window.show_window(1234, restore=True)

    assert calls == [structures.SW_SHOWNOACTIVATE, structures.SW_RESTORE]
