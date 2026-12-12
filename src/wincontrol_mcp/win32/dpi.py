"""DPI awareness and screen geometry."""

from __future__ import annotations

import ctypes

from wincontrol_mcp.win32.structures import user32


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
