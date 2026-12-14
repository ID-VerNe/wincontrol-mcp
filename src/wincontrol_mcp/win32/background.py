"""Background input: post mouse/menu messages into a window's queue.

The physical cursor stays put and the window keeps its z-order; only
conventional Win32 windows honour posted messages (see docs/tools.md for the
capability matrix). No audit here - the server layer owns that.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from wincontrol_mcp.win32.structures import (
    GUITHREADINFO,
    HTMENU,
    MK_LBUTTON,
    MK_MBUTTON,
    MK_RBUTTON,
    POINT,
    WM_CHAR,
    WM_COMMAND,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MBUTTONDOWN,
    WM_MBUTTONUP,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP,
    WM_RBUTTONDOWN,
    WM_RBUTTONUP,
    user32,
)
from wincontrol_mcp.win32.input import resolve_key
from wincontrol_mcp.win32.window import window_rect

BUTTON_MESSAGES = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP),
    "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP),
}
BUTTON_MK = {"left": MK_LBUTTON, "right": MK_RBUTTON, "middle": MK_MBUTTON}
MF_BYPOSITION = 0x0400


def client_point(hwnd: int, x: int, y: int) -> tuple[int, int]:
    pt = POINT(int(x), int(y))
    user32.ScreenToClient(wintypes.HWND(hwnd), ctypes.byref(pt))
    return pt.x, pt.y


def _lparam(x: int, y: int) -> int:
    value = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    return value - 0x100000000 if value >= 0x80000000 else value


def click(
    hwnd: int, x: int, y: int, button: str = "left", double: bool = False, menu: bool = False
) -> dict:
    """Post a click at physical desktop (x, y); returns what was posted."""
    if button not in BUTTON_MESSAGES:
        raise ValueError(f"button must be one of {sorted(BUTTON_MESSAGES)}, got {button!r}")
    if menu:
        lparam = _lparam(x, y)
        down_msg, up_msg = WM_NCLBUTTONDOWN, WM_NCLBUTTONUP
        target = "non-client (HTMENU)"
        client = None
    else:
        cx, cy = client_point(hwnd, x, y)
        lparam = _lparam(cx, cy)
        user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0, lparam)
        down_msg, up_msg = BUTTON_MESSAGES[button]
        target = "client"
        client = (cx, cy)
    for i in range(2 if double else 1):
        if i and not menu:
            # Some apps only treat the second down as a double-click when the
            # pointer position is refreshed between the two clicks.
            user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0, lparam)
        user32.PostMessageW(wintypes.HWND(hwnd), down_msg, HTMENU if menu else BUTTON_MK[button], lparam)
        user32.PostMessageW(wintypes.HWND(hwnd), up_msg, 0, lparam)
        if i == 0 and double:
            time.sleep(0.08)
    return {"target": target, "client": client}


def menu_command(hwnd: int, path: str) -> dict:
    """Walk the native menu by caption path and post WM_COMMAND for its leaf."""
    user32.GetMenu.restype = wintypes.HMENU
    user32.GetSubMenu.restype = wintypes.HMENU
    user32.GetSubMenu.argtypes = [wintypes.HMENU, ctypes.c_int]
    user32.GetMenuItemCount.argtypes = [wintypes.HMENU]
    user32.GetMenuItemID.argtypes = [wintypes.HMENU, ctypes.c_int]
    user32.GetMenuStringW.argtypes = [
        wintypes.HMENU, ctypes.c_int, ctypes.POINTER(wintypes.WCHAR), ctypes.c_int, ctypes.c_uint,
    ]
    hmenu = user32.GetMenu(wintypes.HWND(hwnd))
    if not hmenu:
        raise ValueError("window has no native menu bar")
    parts = [p.strip() for p in path.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"empty menu path: {path!r}")
    cur = hmenu
    trail: list[str] = []
    for depth, part in enumerate(parts):
        count = user32.GetMenuItemCount(cur)
        if count <= 0:
            raise ValueError(f"menu level {depth} ({','.join(trail)}) has no items")
        hit = None
        captions: list[str] = []
        for i in range(count):
            buf = ctypes.create_unicode_buffer(256)
            n = user32.GetMenuStringW(cur, i, buf, 256, MF_BYPOSITION)
            if not n:
                continue
            caption = buf.value.replace("&", "")
            captions.append(caption)
            low = caption.lower()
            if low.startswith(part.lower()) or part.lower() in low:
                hit = i
                trail.append(caption)
                break
        if hit is None:
            raise ValueError(f"menu part {part!r} not found at level {depth} (have: {captions})")
        if depth == len(parts) - 1:
            item_id = user32.GetMenuItemID(cur, hit)
            user32.PostMessageW(wintypes.HWND(hwnd), WM_COMMAND, item_id, 0)
            return {"matched": list(trail), "item_id": item_id}
        sub = user32.GetSubMenu(cur, hit)
        if not sub:
            raise ValueError(f"menu {trail[-1]!r} has no submenu")
        cur = sub
    raise ValueError(f"menu path not found: {path!r}")


def scroll(hwnd: int, amount: int, x: int | None = None, y: int | None = None) -> dict:
    """Post a wheel event at physical (x, y), defaulting to the window centre."""
    if x is None or y is None:
        left, top, right, bottom = window_rect(hwnd)
        x = (left + right) // 2
        y = (top + bottom) // 2
    cx, cy = client_point(hwnd, x, y)
    delta = max(-32768, min(32767, int(amount) * 120))
    # WM_MOUSEMOVE carries client coordinates, but WM_MOUSEWHEEL's lParam is
    # screen coordinates per Win32 (even for posted messages), and its delta is
    # a signed 16-bit value in the high word of wParam.
    user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0, _lparam(cx, cy))
    user32.PostMessageW(
        wintypes.HWND(hwnd), WM_MOUSEWHEEL, (delta & 0xFFFF) << 16, _lparam(x, y)
    )
    return {"client": (cx, cy), "screen": (x, y)}


def focus_target(hwnd: int) -> dict:
    """The control that owns keyboard focus in hwnd's thread, else hwnd.

    Explorer's inline rename puts the edit control in the same UI thread, so
    WM_CHAR has to go to ``hwndFocus``; posting it to the frame is dropped and
    the rename never commits.
    """
    tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), None) or 0)
    if tid:
        info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
            return {"hwnd": int(info.hwndFocus), "target": "focus"}
    return {"hwnd": int(hwnd), "target": "window"}


def _char_units(text: str) -> list[int]:
    raw = text.encode("utf-16-le")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


def key(hwnd: int, tokens: list[str]) -> dict:
    """Post keyboard messages to the focused control of hwnd.

    tokens: "text:..." types literal text (one WM_CHAR per UTF-16 unit); a
    single printable character is treated as text; a named key posts
    WM_KEYDOWN + WM_KEYUP only - the target's message loop translates it into
    the character, so posting WM_CHAR as well would double it. Modifier combos
    are rejected on purpose: posted messages carry no keyboard state, so
    "ctrl+a" would arrive as a bare "a".
    """
    target = focus_target(hwnd)
    hwnd_target = wintypes.HWND(target["hwnd"])
    stats = {"chars": 0, "keydowns": 0, "keyups": 0}
    keys: list[str] = []
    for raw in tokens:
        token = str(raw).strip()
        if not token:
            continue
        if token.lower().startswith("text:"):
            text = token[5:]
            for unit in _char_units(text):
                user32.PostMessageW(hwnd_target, WM_CHAR, unit, 1)
                stats["chars"] += 1
            continue
        if "+" in token:
            raise ValueError(
                f"background key does not support modifier combos ({token!r}): "
                "posted messages carry no keyboard state"
            )
        if len(token) == 1 and token.isprintable():
            for unit in _char_units(token):
                user32.PostMessageW(hwnd_target, WM_CHAR, unit, 1)
                stats["chars"] += 1
            continue
        vk = resolve_key(token)
        user32.PostMessageW(hwnd_target, WM_KEYDOWN, vk, 1)
        stats["keydowns"] += 1
        # No WM_CHAR here on purpose: the target's own message loop runs
        # TranslateMessage, which turns this WM_KEYDOWN into the character.
        # Posting the character as well doubles it (measured with probe.py:
        # one "enter" produced "\\n\\n").
        user32.PostMessageW(hwnd_target, WM_KEYUP, vk, 0xC0000001)
        stats["keyups"] += 1
        keys.append(token.lower())
    return {"target": target["target"], "hwnd": target["hwnd"], "keys": keys, **stats}
