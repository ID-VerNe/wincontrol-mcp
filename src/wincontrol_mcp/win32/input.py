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
