"""Process queries: elevation and image path."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from wincontrol_mcp.win32.structures import advapi32, kernel32


class _TokenElevation(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


def is_elevated() -> bool:
    TOKEN_QUERY = 0x0008
    TOKEN_ELEVATION = 20
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        return False
    try:
        elevation = _TokenElevation()
        size = wintypes.DWORD()
        ok = advapi32.GetTokenInformation(
            token, TOKEN_ELEVATION, ctypes.byref(elevation), ctypes.sizeof(elevation),
            ctypes.byref(size),
        )
        return bool(ok and elevation.TokenIsElevated)
    finally:
        kernel32.CloseHandle(token)


def process_image_path(pid: int) -> str:
    """Full image path for pid, or "" when the process is gone/inaccessible."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value
    finally:
        kernel32.CloseHandle(handle)


def terminate_process(pid: int) -> bool:
    """Terminate pid (used only by close_window(force=True))."""
    PROCESS_TERMINATE = 0x0001
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)
