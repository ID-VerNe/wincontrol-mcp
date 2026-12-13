"""A tiny top-level Win32 window used by selftest to verify real injection.

No child controls, no files: the window records WM_CHAR text, Ctrl+A/Ctrl+L
keydowns and left-button clicks directly in its WndProc. Selftest owns the
window, so it can read the counters without IPC while the MCP server (another
process) injects input into it.
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

from wincontrol_mcp.win32.structures import kernel32, user32

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_PAINT = 0x000F
WM_KEYDOWN = 0x0100
WM_CHAR = 0x0102
WM_LBUTTONDOWN = 0x0201
WM_SETFOCUS = 0x0007
WM_ERASEBKGND = 0x0014

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_EX_TOPMOST = 0x00000008
SW_SHOW = 5
COLOR_WINDOW = 5
VK_CONTROL = 0x11
DT_LEFT = 0x0000
DT_TOP = 0x0000
DT_SINGLELINE = 0x0020


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]
user32.DefWindowProcW.restype = LRESULT
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.DrawTextW.argtypes = [
    wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
    ctypes.POINTER(wintypes.RECT), wintypes.UINT,
]
user32.DrawTextW.restype = ctypes.c_int
user32.PostMessageW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.InvalidateRect.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL,
]
user32.InvalidateRect.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class InjectionProbe:
    """A visible window that records injected text, keys and clicks."""

    def __init__(
        self,
        title: str = "wincontrol selftest probe",
        *,
        x: int = 120,
        y: int = 120,
        width: int = 520,
        height: int = 240,
    ):
        self.title = title
        self._x = int(x)
        self._y = int(y)
        self._width = int(width)
        self._height = int(height)
        self.hwnd: int | None = None
        self.thread_id: int | None = None
        self._lock = threading.Lock()
        self._text = ""
        self._clicks = 0
        self._ctrl_a = 0
        self._ctrl_l = 0
        self._focused = False
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._class_name = f"WincontrolSelftestProbe{id(self):x}"
        self._wndproc = WNDPROC(self._on_message)
        self._instance = kernel32.GetModuleHandleW(None)
        self._closed = False

    # ---------------------------------------------------------- public state
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "hwnd": self.hwnd,
                "title": self.title,
                "text": self._text,
                "clicks": self._clicks,
                "ctrl_a": self._ctrl_a,
                "ctrl_l": self._ctrl_l,
                "focused": self._focused,
            }

    def text(self) -> str:
        return self.snapshot()["text"]

    def is_foreground(self) -> bool:
        return bool(self.hwnd and int(user32.GetForegroundWindow() or 0) == int(self.hwnd))

    def center_screen(self) -> tuple[int, int]:
        if not self.hwnd:
            raise RuntimeError("probe window is not created")
        rect = wintypes.RECT()
        if not user32.GetClientRect(self.hwnd, ctypes.byref(rect)):
            raise RuntimeError("GetClientRect failed")
        point = wintypes.POINT((rect.right - rect.left) // 2, (rect.bottom - rect.top) // 2)
        if not user32.ClientToScreen(self.hwnd, ctypes.byref(point)):
            raise RuntimeError("ClientToScreen failed")
        return int(point.x), int(point.y)

    def describe(self) -> str:
        state = self.snapshot()
        fg = int(user32.GetForegroundWindow() or 0)
        return (
            f"probe={state['hwnd']} fg={fg} text={state['text']!r} "
            f"clicks={state['clicks']} ctrl_a={state['ctrl_a']} "
            f"ctrl_l={state['ctrl_l']} focused={state['focused']}"
        )

    # ------------------------------------------------------------ lifecycle
    def __enter__(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(5.0) or not self.hwnd:
            raise RuntimeError("probe window did not start")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        if self._thread:
            self._thread.join(timeout=3.0)
        if self._thread and self._thread.is_alive() and self.thread_id:
            # WM_QUIT is thread-targeted, not window-targeted.
            user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
            self._thread.join(timeout=1.0)

    # -------------------------------------------------------------- window
    def _run(self) -> None:
        self.thread_id = int(kernel32.GetCurrentThreadId())
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = self._instance
        wc.hbrBackground = wintypes.HBRUSH(COLOR_WINDOW + 1)
        wc.lpszClassName = self._class_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return
        try:
            self.hwnd = int(user32.CreateWindowExW(
                WS_EX_TOPMOST,
                self._class_name, self.title, WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                self._x, self._y, self._width, self._height,
                None, None, self._instance, None,
            ) or 0)
            if not self.hwnd:
                self._ready.set()
                return
            user32.ShowWindow(self.hwnd, SW_SHOW)
            user32.UpdateWindow(self.hwnd)
            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnregisterClassW(self._class_name, self._instance)

    def _on_message(self, hwnd, msg, wparam, lparam):
        msg = int(msg)
        if msg == WM_CHAR:
            char = chr(int(wparam) & 0xFFFF)
            with self._lock:
                if char in ("\r", "\n"):
                    self._text += "\n"
                elif char == "\b":
                    self._text = self._text[:-1]
                elif char >= " ":
                    self._text += char
            user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == WM_KEYDOWN:
            vk = int(wparam)
            if int(user32.GetKeyState(VK_CONTROL)) & 0x8000:
                with self._lock:
                    if vk == ord("A"):
                        self._ctrl_a += 1
                    elif vk == ord("L"):
                        self._ctrl_l += 1
            return 0
        if msg == WM_LBUTTONDOWN:
            with self._lock:
                self._clicks += 1
            return 0
        if msg == WM_SETFOCUS:
            with self._lock:
                self._focused = True
            return 0
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            if hdc:
                rect = wintypes.RECT()
                user32.GetClientRect(hwnd, ctypes.byref(rect))
                text = self.snapshot()["text"]
                user32.DrawTextW(hdc, text, -1, ctypes.byref(rect),
                                 DT_LEFT | DT_TOP | DT_SINGLELINE)
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
