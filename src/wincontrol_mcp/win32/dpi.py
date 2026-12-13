"""DPI awareness and screen geometry."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from wincontrol_mcp.win32.structures import user32


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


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


def monitors() -> list[dict]:
    """Per-monitor geometry and effective DPI, physical pixels, primary first."""
    items: list[dict] = []
    proc = ctypes.WINFUNCTYPE(
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(wintypes.RECT), ctypes.c_void_p,
    )

    def cb(hmon, _hdc, _lprc, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        user32.GetMonitorInfoW(hmon, ctypes.byref(info))
        dpi_x, dpi_y = ctypes.c_uint(96), ctypes.c_uint(96)
        try:
            ctypes.windll.shcore.GetDpiForMonitor(
                hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)  # MDT_EFFECTIVE_DPI
            )
        except Exception:
            pass
        rect = (info.rcMonitor.left, info.rcMonitor.top, info.rcMonitor.right, info.rcMonitor.bottom)
        work = (info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom)
        items.append(
            {
                "device": info.szDevice,
                "rect": list(rect),
                "work_area": list(work),
                "dpi": dpi_x.value,
                "scale": round(dpi_x.value / 96.0, 4),
                "primary": bool(info.dwFlags & 1),  # MONITORINFOF_PRIMARY
            }
        )
        return 1

    user32.EnumDisplayMonitors(None, None, proc(cb), 0)
    items.sort(key=lambda m: (not m["primary"], m["rect"][0]))
    for index, item in enumerate(items):
        item["index"] = index
    return items
