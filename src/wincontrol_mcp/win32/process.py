"""Process queries: elevation, integrity level and image path."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from wincontrol_mcp.win32.structures import advapi32, kernel32


class _TokenElevation(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [("Label", _SidAndAttributes)]


TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
TOKEN_INTEGRITY_LEVEL = 25
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

INTEGRITY_UNTRUSTED = 0x0000
INTEGRITY_LOW = 0x1000
INTEGRITY_MEDIUM = 0x2000
INTEGRITY_HIGH = 0x3000
INTEGRITY_SYSTEM = 0x4000
INTEGRITY_PROTECTED = 0x5000

_INTEGRITY_NAMES = {
    INTEGRITY_UNTRUSTED: "untrusted",
    INTEGRITY_LOW: "low",
    INTEGRITY_MEDIUM: "medium",
    INTEGRITY_HIGH: "high",
    INTEGRITY_SYSTEM: "system",
    INTEGRITY_PROTECTED: "protected",
}

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)


def integrity_name(rid: int) -> str:
    """Human-readable integrity name for a mandatory-label RID."""
    if rid >= INTEGRITY_PROTECTED:
        return "protected"
    if rid >= INTEGRITY_SYSTEM:
        return "system"
    if rid >= INTEGRITY_HIGH:
        return "high"
    if rid >= INTEGRITY_MEDIUM:
        return "medium"
    if rid >= INTEGRITY_LOW:
        return "low"
    return _INTEGRITY_NAMES.get(rid, f"unknown(0x{rid:x})")


def is_elevated() -> bool:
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


def process_integrity(pid: int) -> dict | None:
    """Return ``{"rid", "name"}`` for a process, or None when inaccessible.

    UIPI compares these RIDs: a lower-integrity process cannot inject input or
    post messages into a higher-integrity window.
    """
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
            return None
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(
            token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size)
        )
        if not size.value:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            token, TOKEN_INTEGRITY_LEVEL, buf, size.value, ctypes.byref(size)
        ):
            return None
        label = ctypes.cast(buf, ctypes.POINTER(_TokenMandatoryLabel)).contents
        sid = label.Label.Sid
        if not sid:
            return None
        count_ptr = advapi32.GetSidSubAuthorityCount(sid)
        if not count_ptr:
            return None
        count = int(count_ptr.contents.value)
        if count <= 0:
            return None
        rid_ptr = advapi32.GetSidSubAuthority(sid, count - 1)
        if not rid_ptr:
            return None
        rid = int(rid_ptr.contents.value)
        return {"rid": rid, "name": integrity_name(rid)}
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(handle)


def current_integrity() -> dict | None:
    """Integrity of this server process (None when the token is inaccessible)."""
    return process_integrity(os.getpid())


def can_inject(target: dict | None, current: dict | None) -> bool | None:
    """True/False when both levels are known; None when detection is unavailable."""
    if not target or not current:
        return None
    return int(target["rid"]) <= int(current["rid"])


def process_image_path(pid: int) -> str:
    """Full image path for pid, or "" when the process is gone/inaccessible."""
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
