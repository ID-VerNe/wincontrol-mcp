"""Screenshot encoding and background window rendering.

Pillow lives here; server.py only calls print_window() / encode_image().
"""

from __future__ import annotations

import ctypes
import io
from ctypes import wintypes

from PIL import Image

from win32_common import RECT, gdi32, user32

PW_RENDERFULLCONTENT = 2


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def print_window(hwnd: int) -> Image.Image | None:
    """Render a window's content off-screen; works while the window is occluded.

    Returns None for minimized windows or when PrintWindow renders nothing
    (some hardware-accelerated windows paint blank off-screen).
    """
    if user32.IsIconic(wintypes.HWND(hwnd)):
        return None
    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    screen_dc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h  # negative = top-down rows
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB
    bits = ctypes.c_void_p()
    dib = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not dib or not bits.value:
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)
        return None
    old = gdi32.SelectObject(mem_dc, dib)
    try:
        if not user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, PW_RENDERFULLCONTENT):
            return None
        raw = ctypes.string_at(bits.value, w * h * 4)
        if raw.count(b"\x00") == len(raw):
            return None  # rendered blank
        return Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1).convert("RGB")
    finally:
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(dib)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)


def encode_image(
    img: Image.Image, max_side: int, fmt: str, quality: int
) -> tuple[bytes, str]:
    if img.mode != "RGB":
        img = img.convert("RGB")
    if max_side and max(img.size) > int(max_side):
        img.thumbnail((int(max_side), int(max_side)))
    buf = io.BytesIO()
    if fmt == "jpeg":
        img.save(buf, format="JPEG", quality=max(30, min(100, int(quality))))
        return buf.getvalue(), "image/jpeg"
    img.save(buf, format="PNG")
    return buf.getvalue(), "image/png"
