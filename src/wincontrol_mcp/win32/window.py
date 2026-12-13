"""Window enumeration, lookup, focus and z-order helpers.

All rectangles returned here are physical pixels: the server runs per-monitor
DPI aware, so ``GetWindowRect`` is not virtualized. ``logical_rect`` exposes the
same rectangle in the 96-DPI logical space other (unaware) tools see.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from difflib import SequenceMatcher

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
    SW_MINIMIZE,
    SW_RESTORE,
    SW_SHOW,
    SW_SHOWNA,
    SW_SHOWNOACTIVATE,
    SW_SHOWNORMAL,
    VK_MENU,
    KEYEVENTF_KEYUP,
    WNDENUMPROC,
    WM_CLOSE,
    WS_EX_TOPMOST,
    user32,
)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
_OFFSCREEN = -30000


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


def is_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))


def window_state(hwnd: int) -> str:
    """hidden | minimized | maximized | normal."""
    if not is_visible(hwnd):
        return "hidden"
    if is_minimized(hwnd):
        return "minimized"
    if is_maximized(hwnd):
        return "maximized"
    return "normal"


def window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


def window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def extended_frame_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Visible frame without the invisible resize border (physical pixels)."""
    r = RECT()
    try:
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(r),
            ctypes.sizeof(r),
        )
        if hr == 0 and r.right > r.left and r.bottom > r.top:
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return window_rect(hwnd)


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value


def dpi_scale(hwnd: int) -> float:
    try:
        dpi = user32.GetDpiForWindow(wintypes.HWND(hwnd))
        return dpi / 96.0 if dpi else 1.0
    except Exception:
        return 1.0


def scale_rect(rect: tuple[int, int, int, int], scale: float) -> tuple[int, int, int, int]:
    """Convert a physical-pixel rect to 96-DPI logical pixels."""
    if not scale or scale == 1.0:
        return tuple(rect)
    return tuple(int(round(v / scale)) for v in rect)  # type: ignore[return-value]


def logical_rect(hwnd: int, rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    return scale_rect(rect, dpi_scale(hwnd))


def foreground_window() -> int:
    return user32.GetForegroundWindow()


def dedup_windows(rows: list[dict]) -> list[dict]:
    """Collapse tab-level duplicates while preserving z-order.

    Chrome creates one top-level ``Chrome_WidgetWin_1`` per tab. They share
    pid + rect + class, so only the first (front-most) is addressable; the rest
    are recorded in ``siblings``. Minimized windows all sit at the -32000
    sentinel, so they collapse per (pid, class).
    """
    seen: dict[tuple, dict] = {}
    out: list[dict] = []
    for row in rows:
        left = row["rect"][0]
        if left <= _OFFSCREEN:
            key = (row["pid"], row["class"], "offscreen")
        else:
            key = (row["pid"], row["class"], tuple(row["rect"]))
        if key in seen:
            seen[key]["siblings"].append(row["hwnd"])
            continue
        kept = dict(row)
        kept["siblings"] = []
        seen[key] = kept
        out.append(kept)
    return out


def list_windows(include_hidden: bool = False, dedup: bool = True) -> list[dict]:
    """Top-level windows in z-order (0 = front-most)."""
    fg = foreground_window()
    rows: list[dict] = []

    def cb(hwnd, _lparam):
        title = window_title(hwnd)
        if not title.strip() or is_cloaked(hwnd):
            return True
        state = window_state(hwnd)
        if state == "hidden" and not include_hidden:
            return True
        rect = window_rect(hwnd)
        rows.append(
            {
                "hwnd": int(hwnd),
                "title": title,
                "pid": window_pid(hwnd),
                "class": window_class(hwnd),
                "state": state,
                "rect": list(rect),
                "rect_logical": list(logical_rect(hwnd, rect)),
                "z": len(rows),
                "foreground": hwnd == fg,
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return dedup_windows(rows) if dedup else rows


def enum_windows(callback) -> None:
    """Enumerate visible, titled, non-cloaked top-level windows."""
    for row in list_windows(dedup=False):
        callback(row["hwnd"], row["title"])


def find_window(part: str) -> int | None:
    """Best visible window whose title contains part (case-insensitive).

    Prefers exact titles, then non-minimized windows, then z-order. Tab-level
    duplicates are already collapsed by ``list_windows``.
    """
    needle = part.strip().lower()
    if not needle:
        # An empty needle matches every title; callers would silently operate
        # on whichever window happens to be first in Z-order.
        return None
    matches = [
        (i, row) for i, row in enumerate(list_windows()) if needle in row["title"].lower()
    ]
    if not matches:
        return None
    matches.sort(
        key=lambda item: (
            item[1]["title"].strip().lower() == needle,
            item[1]["state"] != "minimized",
            -item[0],
        ),
        reverse=True,
    )
    return matches[0][1]["hwnd"]


def window_candidates(part: str, limit: int = 3) -> list[dict]:
    """Closest windows for an error message: substring first, then similarity."""
    needle = part.strip().lower()
    rows = list_windows()
    scored = []
    for row in rows:
        title = row["title"].lower()
        if needle and needle in title:
            score = 1.0 + len(needle) / max(len(title), 1)
        else:
            score = SequenceMatcher(None, needle, title).ratio()
        scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [
        {k: row[k] for k in ("hwnd", "title", "pid", "state")}
        for _score, row in scored[:limit]
    ]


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


def show_window(
    hwnd: int, restore: bool = False, maximize: bool = False, activate: bool = True
) -> None:
    """Show / restore / maximize a window, optionally without taking focus.

    activate=False uses the SW_*NOACTIVATE family so a window driven through
    UIA patterns can be laid out (a minimized window has no on-screen bbox)
    without stealing the foreground from the user.
    """
    if activate:
        flag = SW_MAXIMIZE if maximize else (SW_RESTORE if restore else SW_SHOW)
    else:
        flag = SW_SHOWNOACTIVATE if restore else SW_SHOWNA
    user32.ShowWindow(wintypes.HWND(hwnd), flag)


def set_window_state(hwnd: int, state: str) -> None:
    """normal | minimized | maximized using the matching ShowWindow command."""
    flags = {"normal": SW_SHOWNORMAL, "minimized": SW_MINIMIZE, "maximized": SW_MAXIMIZE}
    if state not in flags:
        raise ValueError(f"state must be one of {sorted(flags)}, got {state!r}")
    user32.ShowWindow(wintypes.HWND(hwnd), flags[state])


def post_close(hwnd: int) -> bool:
    """Ask the window to close via WM_CLOSE (returns whether it was posted)."""
    return bool(user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0))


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


def child_windows(hwnd: int, class_name: str | None = None) -> list[int]:
    """Descendant child windows, optionally filtered by class name.

    Chromium puts its web content in a ``Chrome_RenderWidgetHostHWND`` child
    that is not part of the top-level UIA tree, so callers need this to reach
    the page.
    """
    found: list[int] = []

    @WNDENUMPROC
    def collect(child, _lparam):
        if class_name is None or window_class(child) == class_name:
            found.append(int(child))
        return True

    user32.EnumChildWindows(wintypes.HWND(hwnd), collect, 0)
    return found
