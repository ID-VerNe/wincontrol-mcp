"""Shared Win32 structures, constants and input plumbing.

Imported by both server.py (MCP, C:\\.venv) and dexter_driver.py (the dexter
server venv). Depends only on ctypes + stdlib, so it loads in either
interpreter; keep it free of Pillow / websockets / MCP imports.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
DWMWA_CLOAKED = 14


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D

SW_RESTORE = 9
SW_SHOW = 5
SW_MAXIMIZE = 3

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2


def enable_dpi_awareness() -> None:
    """Per-monitor v2 awareness so all coordinates are physical pixels."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def process_awareness() -> int:
    """0 unaware, 1 system aware, 2 per-monitor aware."""
    try:
        value = ctypes.c_int()
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))
        return value.value
    except Exception:
        return 0


def virtual_screen() -> tuple[int, int, int, int]:
    """Virtual desktop rect across all monitors (may start at negative x/y)."""
    return (
        user32.GetSystemMetrics(76),  # SM_XVIRTUALSCREEN
        user32.GetSystemMetrics(77),  # SM_YVIRTUALSCREEN
        user32.GetSystemMetrics(78),  # SM_CXVIRTUALSCREEN
        user32.GetSystemMetrics(79),  # SM_CYVIRTUALSCREEN
    )


def primary_screen() -> tuple[int, int]:
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def is_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
    except Exception:
        return False
    return bool(cloaked.value)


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
    user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
    user32.ShowWindow(wintypes.HWND(hwnd), SW_MAXIMIZE if maximize else SW_RESTORE)
    return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))


def focus_only(hwnd: int) -> bool:
    """Bring hwnd to the foreground without changing its window state."""
    # Alt-release hack: Windows grants foreground permission when it believes
    # the Alt key was released by the user.
    user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
    return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))


def send_inputs(inputs: list[INPUT]) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    n = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise OSError(
            f"SendInput accepted {n}/{len(inputs)} events (lastError={kernel32.GetLastError()})"
        )


def key_event(vk: int, up: bool = False) -> INPUT:
    return INPUT(
        type=INPUT_KEYBOARD,
        u=_INPUTUNION(
            ki=KEYBDINPUT(
                wVk=vk, wScan=0,
                dwFlags=KEYEVENTF_KEYUP if up else 0,
                time=0, dwExtraInfo=None,
            )
        ),
    )


def unicode_units(ch: str) -> list[int]:
    """UTF-16 code units for ch; non-BMP chars (emoji, rare CJK) use two."""
    raw = ch.encode("utf-16-le")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


def unicode_inputs(ch: str) -> list[INPUT]:
    inputs: list[INPUT] = []
    for code in unicode_units(ch):
        inputs.append(
            INPUT(
                type=INPUT_KEYBOARD,
                u=_INPUTUNION(
                    ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=None)
                ),
            )
        )
        inputs.append(
            INPUT(
                type=INPUT_KEYBOARD,
                u=_INPUTUNION(
                    ki=KEYBDINPUT(
                        wVk=0, wScan=code,
                        dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                        time=0, dwExtraInfo=None,
                    )
                ),
            )
        )
    return inputs


def type_text(text: str, interval: float = 0.015) -> None:
    for ch in text:
        send_inputs(unicode_inputs(ch))
        time.sleep(interval)


def press_enter() -> None:
    send_inputs([key_event(VK_RETURN), key_event(VK_RETURN, up=True)])


def click_at(x: int, y: int, right: bool = False) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(
        MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0
    )
    time.sleep(0.06)
    user32.mouse_event(
        MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP, 0, 0, 0, 0
    )


def wheel_at(x: int, y: int, scroll: float) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(round(scroll * 120)), 0)


def is_topmost(hwnd: int) -> bool:
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
    return bool(style & WS_EX_TOPMOST)


def set_topmost(hwnd: int, on: bool) -> None:
    user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(HWND_TOPMOST if on else HWND_NOTOPMOST),
        0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE,
    )
