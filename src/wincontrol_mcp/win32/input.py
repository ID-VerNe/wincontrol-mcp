"""Keyboard and mouse input injection (SendInput / mouse_event / SetCursorPos)."""

from __future__ import annotations

import ctypes
import time

from wincontrol_mcp.win32.structures import (
    INPUT,
    INPUT_KEYBOARD,
    KEYBDINPUT,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_WHEEL,
    POINT,
    VK_RETURN,
    _INPUTUNION,
    kernel32,
    user32,
)


def cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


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


# ------------------------------------------------------------------ key names
# Shared with the background (posted-key) path so "enter" means the same thing
# whether the key is injected or posted.

VK_NAMES = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "printscreen": 0x2C, "capslock": 0x14, "menu": 0x5D, "apps": 0x5D,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B, "meta": 0x5B,
}

def resolve_key(token: str) -> int:
    t = (token or "").strip().lower()
    if not t:
        raise ValueError("empty key")
    if t in VK_NAMES:
        return VK_NAMES[t]
    if len(t) == 1 and t.isalnum():
        return ord(t.upper())
    if t[0] == "f" and t[1:].isdigit():
        n = int(t[1:])
        if 1 <= n <= 24:
            return 0x6F + n  # F1=0x70 ... F24=0x87
        raise ValueError(f"unknown function key: {token!r} (F1-F24)")
    raise ValueError(f"unknown key: {token!r}")


def is_key_token(token: str) -> bool:
    t = (token or "").strip().lower()
    if not t:
        return False
    if t in VK_NAMES:
        return True
    if len(t) == 1 and t.isalnum():
        return True
    return t[0] == "f" and t[1:].isdigit() and 1 <= int(t[1:]) <= 24
