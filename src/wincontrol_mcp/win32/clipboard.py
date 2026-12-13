"""Win32 clipboard text get/set with retry on a busy clipboard."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from wincontrol_mcp.win32.structures import kernel32, user32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p


class ClipboardBusy(RuntimeError):
    """Another process kept the clipboard open for all retries."""


def _open(retries: int = 3) -> None:
    for attempt in range(retries):
        if user32.OpenClipboard(None):
            return
        time.sleep(0.05 * (attempt + 1))
    raise ClipboardBusy(
        f"clipboard is held by another process (OpenClipboard failed {retries} times); "
        "retry once the other app finishes copying"
    )


def _utf16_payload(text: str) -> bytes:
    return text.encode("utf-16-le") + b"\x00\x00"


def get_text() -> str:
    _open()
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise OSError("GlobalLock failed for clipboard text")
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_text(text: str) -> int:
    payload = _utf16_payload(text)
    _open()
    try:
        if not user32.EmptyClipboard():
            raise OSError("EmptyClipboard failed")
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            raise MemoryError("GlobalAlloc failed for clipboard text")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            raise OSError("GlobalLock failed for clipboard text")
        ctypes.memmove(pointer, payload, len(payload))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise OSError("SetClipboardData failed")
        # Success: the system owns the handle now, do not free it.
        return len(text)
    finally:
        user32.CloseClipboard()
