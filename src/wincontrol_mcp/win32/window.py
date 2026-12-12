"""Window enumeration, lookup, focus and z-order helpers."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from wincontrol_mcp.win32.structures import (
    DWMWA_CLOAKED,
    GWL_EXSTYLE,
    HWND_NOTOPMOST,
    HWND_TOPMOST,
    RECT,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_NOZORDER,
    SWP_SHOWWINDOW,
    SW_MAXIMIZE,
    SW_RESTORE,
    SW_SHOW,
    VK_MENU,
    KEYEVENTF_KEYUP,
    WNDENUMPROC,
    WS_EX_TOPMOST,
    user32,
)


def is_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
    except Exception:
        return False
    return bool(cloaked.value)


def is_minimized(hwnd: int) -> bool:
    return bool(user32.IsIconic(wintypes.HWND(hwnd)))


def is_maximized(hwnd: int) -> bool:
    return bool(user32.IsZoomed(wintypes.HWND(hwnd)))


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value


def foreground_window() -> int:
    return user32.GetForegroundWindow()


def enum_windows(callback) -> None:
    """Enumerate visible, titled, non-cloaked top-level windows."""

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if not title.strip() or is_cloaked(hwnd):
            return True
        callback(hwnd, title)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)


def find_window(part: str) -> int | None:
    """First visible window whose title contains part (case-insensitive)."""
    needle = part.strip().lower()
    if not needle:
        # An empty needle matches every title; callers would silently operate
        # on whichever window happens to be first in Z-order.
        return None
    found: list[int] = []

    def cb(hwnd, title):
        if needle in title.lower():
            found.append(hwnd)

    enum_windows(cb)
    return found[0] if found else None


def focus_window(hwnd: int, maximize: bool = False) -> bool:
    """Activate the window, optionally maximizing it."""
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    user32.ShowWindow(wintypes.HWND(hwnd), SW_MAXIMIZE if maximize else SW_RESTORE)
    return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))


def focus_only(hwnd: int) -> bool:
    """Bring hwnd to the foreground without changing its window state."""
    # Alt-release hack: Windows grants foreground permission when it believes
    # the Alt key was released by the user.
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))


def show_window(hwnd: int, restore: bool = False, maximize: bool = False) -> None:
    user32.ShowWindow(
        wintypes.HWND(hwnd), SW_MAXIMIZE if maximize else (SW_RESTORE if restore else SW_SHOW)
    )


def is_topmost(hwnd: int) -> bool:
    style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
    return bool(style & WS_EX_TOPMOST)


def set_topmost(hwnd: int, on: bool) -> None:
    user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(HWND_TOPMOST if on else HWND_NOTOPMOST),
        0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE,
    )


def set_window_rect(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    """Place the window at physical pixels; z-order left unchanged."""
    return bool(user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(0),
        int(x), int(y), int(w), int(h), SWP_NOZORDER | SWP_SHOWWINDOW,
    ))
