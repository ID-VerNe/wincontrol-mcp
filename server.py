"""Windows mouse & keyboard control, exposed as an MCP server.

Lets an AI agent see the screen and drive mouse/keyboard directly:

- screenshot          capture the virtual desktop (all monitors) or a region
- window_image        background window capture (PrintWindow, occlusion-safe)
- dexter_act          hand a short mouse instruction to the local Dexter-1
                      0.8B VLA model, which locates and clicks for you
- click / move        click (left/right/middle, single/double) or move cursor
- scroll / drag       wheel scrolling and left-button drag
- type_text           Unicode text input (CJK-safe)
- press_key           key combos: "ctrl+c", "alt+tab", "win+r", "enter", ...
- bg_click / bg_menu / bg_scroll
                      background input posted into a window's message queue
                      (physical cursor untouched, window not focused)
- window_list / focus_window / set_window_rect / cursor_pos / system_info

Coordinate space: physical pixels of the virtual desktop (the space
GetCursorPos reports). The process is per-monitor DPI aware, so DPI scaling
never skews coordinates. Every mutating action is appended to actions.log
next to this file as a JSON line (audit trail).

Elevation boundary: Windows UIPI blocks input injection into higher-integrity
windows (e.g. elevated Task Manager, UAC dialogs, admin apps). This server can
control those only when it itself runs elevated (system_info reports this).

Optional Dexter-1 grounding (dexter_act) needs the Dexter VLA server plus a
driver script; point WINCONTROL_DEXTER_SERVER_DIR / WINCONTROL_DEXTER_DRIVER /
WINCONTROL_DEXTER_PYTHON at them (see README). All other tools work without it.

Run over stdio:  python server.py
OpenCode:        opencode mcp add wincontrol --global -- <python> <this file>
"""

from __future__ import annotations

import base64
import ctypes
import functools
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime, timezone

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from PIL import Image, ImageGrab

# --------------------------------------------------------------- Win32 setup

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
advapi32 = ctypes.windll.advapi32
gdi32 = ctypes.windll.gdi32

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
user32.SetWindowPos.restype = wintypes.BOOL

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.c_uint]
user32.PrintWindow.restype = wintypes.BOOL
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]

PW_RENDERFULLCONTENT = 2

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
HTMENU = 0x02
MK_LBUTTON = 0x0002
MK_RBUTTON = 0x0008
MK_MBUTTON = 0x0010

user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]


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


def _enable_dpi_awareness() -> None:
    """Per-monitor v2 awareness so all coordinates are physical pixels."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]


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

SW_RESTORE = 9
SW_SHOW = 5
SW_MAXIMIZE = 3

DWMWA_CLOAKED = 14

_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

_VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "printscreen": 0x2C, "capslock": 0x14, "menu": 0x5D, "apps": 0x5D,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B, "meta": 0x5B,
}

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "actions.log")
_audit_lock = threading.Lock()

# Dexter-1 closed-loop driver (bundled: dexter_driver.py next to this file).
# Optional: set WINCONTROL_DEXTER_SERVER_DIR / WINCONTROL_DEXTER_DRIVER /
# WINCONTROL_DEXTER_PYTHON to override. DEXTER_SERVER_DIR defaults to a `dexter`
# clone sitting next to this directory (../dexter/server).
_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)
DEXTER_SERVER_DIR = os.environ.get(
    "WINCONTROL_DEXTER_SERVER_DIR", os.path.join(_PARENT, "dexter", "server")
)
DEXTER_DRIVER = os.environ.get(
    "WINCONTROL_DEXTER_DRIVER", os.path.join(_HERE, "dexter_driver.py")
)
DEXTER_PYTHON = os.environ.get(
    "WINCONTROL_DEXTER_PYTHON", os.path.join(DEXTER_SERVER_DIR, ".venv", "Scripts", "python.exe")
)
DEXTER_RUNS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dexter_runs")
# The served input grid Dexter-1 was compiled for. A capture of exactly this
# size passes the server's fit_view untouched, at ANY desktop position (the
# fit only depends on the size, not the offset) - so the capture box can sit
# on any monitor, including negative coordinates.
DEXTER_CAPTURE_W, DEXTER_CAPTURE_H = 1280, 800
DEXTER_HOST = os.environ.get("WINCONTROL_DEXTER_HOST", "127.0.0.1")
DEXTER_PORT = int(os.environ.get("WINCONTROL_DEXTER_PORT", "8765"))
DEXTER_DEVICE = os.environ.get("WINCONTROL_DEXTER_DEVICE", "cuda:0")
DEXTER_AUTOSTART = os.environ.get("WINCONTROL_DEXTER_AUTOSTART", "1").lower() not in (
    "0", "false", "no", "off"
)
DEXTER_SERVER_LOG = os.path.join(_HERE, "dexter_server.log")
# A server we started is stopped after this many idle seconds so its ~2.7GB
# of VRAM is released; the next dexter_act call loads it again. 0 disables.
DEXTER_IDLE_STOP = float(os.environ.get("WINCONTROL_DEXTER_IDLE_STOP", "600"))
DEXTER_PID_FILE = os.path.join(_HERE, "dexter_server.pid")
_dexter_start_lock = threading.Lock()
_dexter_pid: int | None = None
_dexter_last_use = 0.0
_dexter_starting = False
_dexter_watchdog_started = False


def _pid_alive(pid: int) -> bool:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def _pid_image_path(pid: int) -> str:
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


def _read_pid_file() -> int | None:
    try:
        with open(DEXTER_PID_FILE, "r", encoding="ascii") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _write_pid_file(pid: int | None) -> None:
    try:
        if pid is None:
            os.remove(DEXTER_PID_FILE)
        else:
            with open(DEXTER_PID_FILE, "w", encoding="ascii") as fh:
                fh.write(str(pid))
    except OSError:
        pass


def _adopt_owned_server() -> None:
    """Re-attach to a server a previous MCP process started (pid file)."""
    global _dexter_pid
    owned_root = os.path.normcase(os.path.abspath(DEXTER_SERVER_DIR))
    if _dexter_pid is not None:
        # Re-check the image path every time: a stale pid can be reused by an
        # unrelated process, and the watchdog would then kill that process.
        path = _pid_image_path(_dexter_pid)
        if path and owned_root in os.path.normcase(os.path.abspath(path)):
            return
        _dexter_pid = None
    pid = _read_pid_file()
    if pid is None:
        return
    path = _pid_image_path(pid)
    if path and owned_root in os.path.normcase(os.path.abspath(path)):
        _dexter_pid = pid
    else:
        _write_pid_file(None)


def _stop_owned_server(pid: int) -> bool:
    try:
        proc = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return False
    return proc.returncode == 0


def _dexter_watchdog() -> None:
    global _dexter_pid
    while True:
        time.sleep(20.0)
        if DEXTER_IDLE_STOP <= 0 or _dexter_starting:
            continue
        if time.time() - _dexter_last_use < DEXTER_IDLE_STOP:
            continue
        # Re-check under the start lock: a dexter_act may have just passed the
        # port probe and be about to use the server we are about to kill.
        with _dexter_start_lock:
            if _dexter_starting or time.time() - _dexter_last_use < DEXTER_IDLE_STOP:
                continue
            _adopt_owned_server()
            pid = _dexter_pid
            if pid is None:
                continue
            if not _stop_owned_server(pid):
                # Keep the pid file; the next tick retries the kill.
                continue
            if _dexter_pid == pid:
                _dexter_pid = None
            _write_pid_file(None)


def _start_dexter_watchdog() -> None:
    global _dexter_watchdog_started
    if _dexter_watchdog_started:
        return
    _dexter_watchdog_started = True
    threading.Thread(
        target=_dexter_watchdog, name="dexter-idle-watch", daemon=True
    ).start()


def _dexter_port_open(timeout: float = 0.3) -> bool:
    """True when the Dexter websocket server answers HTTP (model loaded).

    A bare TCP connect makes websockets log `InvalidMessage: did not receive
    a valid HTTP request` on every probe, so send a minimal HTTP request and
    accept any HTTP status line.
    """
    try:
        with socket.create_connection((DEXTER_HOST, DEXTER_PORT), timeout=timeout) as sock:
            # A valid-looking upgrade to a non-/ws path: the server's route
            # check answers 404 instead of logging a protocol error.
            sock.sendall(
                b"GET /health HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            return sock.recv(64).startswith(b"HTTP/")
    except OSError:
        return False


def _ensure_dexter_server() -> None:
    """Start `dexter-server serve` on first use when nothing is listening.

    Without this, every dexter_act call fails with a bare websocket
    connection error after the machine reboots / the terminal that hosted the
    server closes - and the agent falls back to guessing click coordinates.
    A server started here is stopped by the idle watchdog after
    DEXTER_IDLE_STOP seconds without use, freeing its VRAM.
    """
    global _dexter_last_use, _dexter_pid, _dexter_starting
    _dexter_last_use = time.time()
    _start_dexter_watchdog()
    if _dexter_port_open():
        _adopt_owned_server()
        return
    if not DEXTER_AUTOSTART:
        raise ToolError(
            f"Dexter-1 server is not listening on {DEXTER_HOST}:{DEXTER_PORT} and "
            "WINCONTROL_DEXTER_AUTOSTART=0; start it with `dexter-server serve` "
            "(see README) and retry"
        )
    with _dexter_start_lock:
        _dexter_starting = True
        try:
            if _dexter_port_open():
                _adopt_owned_server()
                return
            if not os.path.exists(DEXTER_PYTHON):
                raise ToolError(
                    f"Dexter-1 venv python not found at {DEXTER_PYTHON}; set "
                    "WINCONTROL_DEXTER_PYTHON (see README)"
                )
            exe = os.path.join(os.path.dirname(DEXTER_PYTHON), "dexter-server.exe")
            if os.path.exists(exe):
                argv = [exe, "serve"]
            else:
                argv = [
                    DEXTER_PYTHON, "-c",
                    "import sys; from dexter_server.server import main; "
                    "sys.exit(main(['serve'] + sys.argv[1:]))",
                ]
            argv += ["--host", DEXTER_HOST, "--port", str(DEXTER_PORT), "--device", DEXTER_DEVICE]
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
            popen_env = os.environ.copy()
            popen_env.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            model_cache = os.path.join(
                os.path.expanduser("~"), ".cache", "huggingface", "hub",
                "models--SteelmanLabs--Dexter-1-0.8B",
            )
            if os.path.isdir(model_cache):
                popen_env.setdefault("HF_HUB_OFFLINE", "1")
            with open(DEXTER_SERVER_LOG, "ab") as log:
                proc = subprocess.Popen(
                    argv,
                    cwd=DEXTER_SERVER_DIR,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                    env=popen_env,
                )
            _dexter_pid = proc.pid
            _write_pid_file(proc.pid)
            deadline = time.time() + 90
            while time.time() < deadline:
                if _dexter_port_open():
                    # Count idle time from readiness, not from before the ~55s load,
                    # or the watchdog would stop the server mid-startup.
                    _dexter_last_use = time.time()
                    return
                if proc.poll() is not None:
                    _dexter_pid = None
                    _write_pid_file(None)
                    raise ToolError(
                        f"Dexter-1 server exited with code {proc.returncode} before "
                        f"listening; check {DEXTER_SERVER_LOG}"
                    )
                time.sleep(0.5)
            _stop_owned_server(proc.pid)
            _dexter_pid = None
            _write_pid_file(None)
            raise ToolError(
                f"Dexter-1 server did not start listening on {DEXTER_HOST}:{DEXTER_PORT} "
                f"within 90s; check {DEXTER_SERVER_LOG}"
            )
        finally:
            _dexter_starting = False


# ------------------------------------------------------------ input plumbing

def _send(inputs: list[INPUT]) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    n = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise OSError(
            f"SendInput accepted {n}/{len(inputs)} events (lastError={kernel32.GetLastError()})"
        )


def _mouse_event(flag: int, data: int = 0) -> None:
    user32.mouse_event(flag, 0, 0, data, 0)


def _key(vk: int, up: bool = False) -> INPUT:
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


def _unicode_units(ch: str) -> list[int]:
    """UTF-16 code units for ch; non-BMP chars (emoji, rare CJK) use two."""
    raw = ch.encode("utf-16-le")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


def _unicode_pair(ch: str) -> list[INPUT]:
    inputs: list[INPUT] = []
    for code in _unicode_units(ch):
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


def _resolve_key(token: str) -> int:
    t = token.strip().lower()
    if t in _VK:
        return _VK[t]
    if len(t) == 1 and t.isalnum():
        return ord(t.upper())
    if t[0] == "f" and t[1:].isdigit():
        n = int(t[1:])
        if 1 <= n <= 24:
            return 0x6F + n  # F1=0x70 ... F24=0x87
        raise ValueError(f"unknown function key: {token!r} (F1-F24)")
    raise ValueError(f"unknown key: {token!r}")


# ------------------------------------------------------------ screen / windows

def _virtual_rect() -> tuple[int, int, int, int]:
    x = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    y = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    w = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    h = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    return x, y, w, h


def _get_cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _check_bounds(x: int, y: int) -> None:
    vx, vy, vw, vh = _virtual_rect()
    if not (vx <= x < vx + vw and vy <= y < vy + vh):
        raise ValueError(f"({x}, {y}) is outside the virtual desktop [{vx}, {vy}, {vx + vw}, {vy + vh}]")


def _focus_only(hwnd: int) -> bool:
    """Bring hwnd to the foreground without changing its window state."""
    # Alt-release hack: Windows grants foreground permission when it believes
    # the Alt key was released by the user.
    user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
    return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))


def _enum_windows(callback) -> None:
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
        if not title.strip():
            return True
        cloaked = ctypes.c_int(0)
        try:
            ctypes.windll.dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
            )
        except Exception:
            pass
        if cloaked.value:
            return True
        callback(hwnd, title)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)


def _find_window(part: str) -> int | None:
    found: list[int] = []
    needle = part.strip().lower()
    if not needle:
        # An empty needle matches every title; callers would silently operate
        # on whichever window happens to be first in Z-order.
        return None

    def cb(hwnd, title):
        if needle in title.lower():
            found.append(hwnd)

    _enum_windows(cb)
    return found[0] if found else None


def _is_elevated() -> bool:
    TOKEN_QUERY = 0x0008
    TOKEN_ELEVATION = 20

    class _TokElev(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wintypes.DWORD)]

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        return False
    try:
        elev = _TokElev()
        size = wintypes.DWORD()
        ok = advapi32.GetTokenInformation(
            token, TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(size)
        )
        return bool(ok and elev.TokenIsElevated)
    finally:
        kernel32.CloseHandle(token)


def _dpi_awareness() -> int:
    try:
        value = ctypes.c_int()
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))
        return value.value
    except Exception:
        return 0


def _print_window(hwnd: int) -> "Image.Image | None":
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


def _encode_image(
    img: "Image.Image", max_side: int, fmt: str, quality: int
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


def _audit(tool: str, payload: dict) -> None:
    try:
        line = (
            json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "tool": tool,
                    **payload,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        with _audit_lock, open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def safe(fn):
    """Turn any tool-body exception into a ToolError.

    Two reasons (observed with mcp 2.2.0 on Windows):
    - The SDK logs unexpected exceptions with a full traceback to stderr. When
      the parent never reads the stderr pipe, that write can fill the pipe
      buffer and stall the event loop, so the server stops answering entirely.
      ToolError is logged as a single info line instead.
    - The SDK hides unexpected exception text from the client ("Error
      executing tool <name>"); a ToolError keeps its message, so the calling
      agent sees what actually failed.
    """

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

    return wrapped


# ---------------------------------------------------------------- MCP server

server = MCPServer(
    name="wincontrol",
    instructions=(
        "Control this Windows machine's mouse and keyboard. "
        "RULE: to click anything you located visually, call dexter_act(instruction, "
        "window=...) - the local Dexter-1 0.8B model finds the target and clicks it. "
        "Do NOT compute pixel coordinates from screenshot(); that is guessing and misses. "
        "click() is only for coordinates already returned by a tool (e.g. dexter_act output). "
        "Typical loop: dexter_act -> screenshot to verify -> type_text/press_key as needed. "
        "All coordinate arguments share the virtual-desktop physical-pixel space; "
        "dexter_act works on every monitor, including negative coordinates. "
        "Elevated (admin) windows reject injected input unless this server itself runs "
        "elevated; system_info() reports that. "
        "Every mutating action is logged to actions.log next to the server file."
    ),
)


@server.tool()
@safe
def screenshot(
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    window: str = "",
    max_side: int = 0,
    fmt: str = "png",
    quality: int = 90,
) -> list[TextContent | ImageContent]:
    """Capture the screen and return it as an image.

    For looking and for verifying what happened - do NOT estimate click
    coordinates from the image; hand the target to dexter_act() instead.

    Region selection, in priority order: `window` (title substring -> that
    window's rectangle), explicit x/y/width/height, or the whole virtual
    desktop (all monitors). max_side>0 downscales the longest edge so a
    multi-monitor grab stays small in the agent's context; fmt='jpeg' with
    quality shrinks the payload further. The text part reports the captured
    region and the current cursor position; click/move coordinates use the
    same physical-pixel space.
    """
    vx, vy, vw, vh = _virtual_rect()
    area = (x, y, width, height)
    if not window and any(v is not None for v in area) and not all(v is not None for v in area):
        raise ValueError("x/y/width/height must be given together")
    if window:
        hwnd = _find_window(window)
        if hwnd is None:
            raise ValueError(f"no visible window matching {window!r}; use window_list()")
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        bbox = (max(vx, r.left), max(vy, r.top), min(vx + vw, r.right), min(vy + vh, r.bottom))
    elif all(v is not None for v in area):
        x0 = max(vx, min(int(x), vx + vw))
        y0 = max(vy, min(int(y), vy + vh))
        x1 = max(x0, min(int(x) + int(width), vx + vw))
        y1 = max(y0, min(int(y) + int(height), vy + vh))
        bbox = (x0, y0, x1, y1)
    else:
        bbox = (vx, vy, vx + vw, vy + vh)

    if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        if window:
            raise ValueError(f"window {window!r} is off-screen or minimized; restore it first")
        raise ValueError(f"empty capture region {bbox}")

    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    src_w, src_h = img.size
    payload, mime = _encode_image(img, max_side, fmt, quality)
    out_w, out_h = img.size
    size_note = f"{src_w}x{src_h}"
    if (out_w, out_h) != (src_w, src_h):
        size_note += f" (downscaled to {out_w}x{out_h})"
    cx, cy = _get_cursor_pos()
    info = (
        f"captured {size_note} px, region=[{bbox[0]}, {bbox[1]}, {bbox[2]}, {bbox[3]}], "
        f"cursor=({cx}, {cy}); click/move coordinates use this same physical-pixel space"
    )
    return [
        TextContent(type="text", text=info),
        ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=mime),
    ]


@server.tool()
@safe
def window_image(
    title: str,
    max_side: int = 0,
    fmt: str = "png",
    quality: int = 90,
) -> list[TextContent | ImageContent]:
    """Capture a window's pixels WITHOUT focusing it (background capture).

    Renders the window off-screen with PrintWindow(PW_RENDERFULLCONTENT), so
    the window may be behind other windows - nothing is brought to the
    foreground and the user keeps working. Minimized windows have no rendered
    content and are refused; some hardware-accelerated windows paint blank
    off-screen, in which case we fall back to grabbing the window's rect from
    the screen (that requires the window to be visible). max_side / fmt /
    quality behave like screenshot().
    """
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list()")
    img = _print_window(hwnd)
    source = "printwindow (background, occluded-safe)"
    if img is None:
        if user32.IsIconic(wintypes.HWND(hwnd)):
            raise ValueError(f"window {title!r} is minimized; restore it first (focus_window)")
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        vx, vy, vw, vh = _virtual_rect()
        bbox = (max(vx, r.left), max(vy, r.top), min(vx + vw, r.right), min(vy + vh, r.bottom))
        if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            raise ValueError(f"window {title!r} is off-screen and PrintWindow rendered nothing")
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
        source = "screen-grab fallback (window must be visible)"
    src_w, src_h = img.size
    payload, mime = _encode_image(img, max_side, fmt, quality)
    out_w, out_h = img.size
    size_note = f"{src_w}x{src_h}"
    if (out_w, out_h) != (src_w, src_h):
        size_note += f" (downscaled to {out_w}x{out_h})"
    info = f"window {title!r}: {size_note} px via {source}; window not focused"
    return [
        TextContent(type="text", text=info),
        ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=mime),
    ]


def _client_point(hwnd: int, x: int, y: int) -> tuple[int, int]:
    pt = POINT(int(x), int(y))
    user32.ScreenToClient(wintypes.HWND(hwnd), ctypes.byref(pt))
    return pt.x, pt.y


_BUTTON_MK = {"left": MK_LBUTTON, "right": MK_RBUTTON, "middle": MK_MBUTTON}
_BUTTON_MESSAGES = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP),
    "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP),
}


@server.tool()
@safe
def bg_click(
    title: str, x: int, y: int, button: str = "left", double: bool = False, menu: bool = False
) -> str:
    """Post a synthetic mouse click straight into a window's message queue.

    Background input: the physical cursor does NOT move and the window is NOT
    focused, so the user keeps using the machine. Works for conventional Win32
    windows (editors, dialogs, many tools); GPU-composited, Chromium/Electron
    and game-style apps commonly ignore posted mouse messages - verify with
    window_image() after clicking. x, y are physical desktop coordinates.

    menu=False (default): client-area click - coordinates are converted to the
    window's client space and WM_LBUTTONDOWN/UP are posted.
    menu=True: the target lives in the NON-client area (native menu bar items,
    title-bar controls). Native menus hit-test in screen coordinates via
    WM_NCLBUTTONDOWN/UP with HTMENU, so client messages never reach them.
    """
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list()")
    if button not in _BUTTON_MESSAGES:
        raise ValueError(f"button must be one of {sorted(_BUTTON_MESSAGES)}, got {button!r}")
    if menu:
        lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
        if lparam >= 0x80000000:
            lparam -= 0x100000000
        down_msg, up_msg = WM_NCLBUTTONDOWN, WM_NCLBUTTONUP
        target = "non-client (HTMENU)"
        client = None
    else:
        cx, cy = _client_point(hwnd, x, y)
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        if lparam >= 0x80000000:
            lparam -= 0x100000000
        user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0, lparam)
        down_msg, up_msg = _BUTTON_MESSAGES[button]
        target = "client"
        client = (cx, cy)
    for i in range(2 if double else 1):
        if i and not menu:
            # Some apps only treat the second down as a double-click when the
            # pointer position is refreshed between the two clicks.
            user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0, lparam)
        user32.PostMessageW(wintypes.HWND(hwnd), down_msg, HTMENU if menu else _BUTTON_MK[button], lparam)
        user32.PostMessageW(wintypes.HWND(hwnd), up_msg, 0, lparam)
        if i == 0 and double:
            time.sleep(0.08)
    _audit("bg_click", {"title": title, "screen": [x, y], "client": list(client) if client else None,
                        "button": button, "double": double, "menu": menu})
    return (
        f"posted {button}{' double' if double else ''} click ({target}) to {title!r} at ({x}, {y}); "
        "physical cursor untouched, window not focused"
    )


@server.tool()
@safe
def bg_menu(title: str, path: str) -> str:
    """Execute a native menu item in the background by its menu path.

    Native menu bars live in the non-client area; posted mouse messages do not
    reach them reliably (tested: no popup appears). Instead this walks the
    window's menu (GetMenu / GetSubMenu / GetMenuItemID) and posts WM_COMMAND
    with the leaf item's ID - no mouse, no popup, no foreground, and the
    command executes exactly like a real menu click.

    path: comma-separated menu captions as displayed, e.g. "编辑,全选".
    Captions may carry accelerator suffixes ("文件(F)"); a part matches when
    it is a prefix of, or contained in, the caption (case-insensitive).
    """
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list()")
    user32.GetMenu.restype = wintypes.HMENU
    user32.GetSubMenu.restype = wintypes.HMENU
    user32.GetSubMenu.argtypes = [wintypes.HMENU, ctypes.c_int]
    user32.GetMenuItemCount.argtypes = [wintypes.HMENU]
    user32.GetMenuItemID.argtypes = [wintypes.HMENU, ctypes.c_int]
    user32.GetMenuStringW.argtypes = [wintypes.HMENU, ctypes.c_int, ctypes.POINTER(wintypes.WCHAR), ctypes.c_int, ctypes.c_uint]
    hmenu = user32.GetMenu(wintypes.HWND(hwnd))
    if not hmenu:
        raise ValueError(f"window {title!r} has no native menu bar")
    parts = [p.strip() for p in path.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"empty menu path: {path!r}")
    cur = hmenu
    trail: list[str] = []
    for depth, part in enumerate(parts):
        count = user32.GetMenuItemCount(cur)
        if count <= 0:
            raise ValueError(f"menu level {depth} ({','.join(trail)}) has no items")
        hit = None
        captions: list[str] = []
        for i in range(count):
            buf = ctypes.create_unicode_buffer(256)
            n = user32.GetMenuStringW(cur, i, buf, 256, 0x0400)  # MF_BYPOSITION
            if not n:
                continue
            caption = buf.value.replace("&", "")
            captions.append(caption)
            low = caption.lower()
            if low.startswith(part.lower()) or part.lower() in low:
                hit = i
                trail.append(caption)
                break
        if hit is None:
            raise ValueError(
                f"menu part {part!r} not found at level {depth} (have: {captions})"
            )
        if depth == len(parts) - 1:
            item_id = user32.GetMenuItemID(cur, hit)
            user32.PostMessageW(wintypes.HWND(hwnd), 0x0111, item_id, 0)  # WM_COMMAND
            _audit("bg_menu", {"title": title, "path": path, "matched": list(trail), "item_id": item_id})
            return (
                f"posted WM_COMMAND id={item_id} for menu path {' -> '.join(trail)} on {title!r}; "
                "no popup, no mouse, window not focused"
            )
        sub = user32.GetSubMenu(cur, hit)
        if not sub:
            raise ValueError(f"menu {trail[-1]!r} has no submenu")
        cur = sub
    raise ValueError(f"menu path not found: {path!r}")


@server.tool()
@safe
def bg_scroll(title: str, amount: int, x: int | None = None, y: int | None = None) -> str:
    """Post wheel events into a window's message queue (background scrolling).

    Same reach as bg_click: conventional Win32 windows yes, GPU-composited /
    Chromium apps often no. amount in wheel ticks (positive up, negative down).
    x, y are physical desktop coordinates; default to the window's center.
    """
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list()")
    if x is None or y is None:
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        x = (r.left + r.right) // 2
        y = (r.top + r.bottom) // 2
    cx, cy = _client_point(hwnd, x, y)
    delta = max(-32768, min(32767, int(amount) * 120))
    # WM_MOUSEMOVE carries client coordinates, but WM_MOUSEWHEEL's lParam is
    # screen coordinates per Win32 (even for posted messages), and its delta is
    # a signed 16-bit value in the high word of wParam.
    user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEMOVE, 0,
                        ((cy & 0xFFFF) << 16) | (cx & 0xFFFF))
    user32.PostMessageW(wintypes.HWND(hwnd), WM_MOUSEWHEEL, (delta & 0xFFFF) << 16,
                        ((y & 0xFFFF) << 16) | (x & 0xFFFF))
    _audit("bg_scroll", {"title": title, "screen": [x, y], "amount": amount})
    return f"posted {amount} wheel ticks to {title!r} at client ({cx}, {cy}); cursor untouched"


@server.tool()
@safe
def click(x: int, y: int, button: str = "left", double: bool = False) -> str:
    """Click at an exact pixel you already know (escape hatch, use sparingly).

    NEVER estimate x/y by eyeballing a screenshot - that is what
    dexter_act() is for. Legitimate uses: re-clicking a point returned by an
    earlier tool result (dexter_act capture, an app's own coordinates), or a
    target whose pixel position is known exactly from the app/API.

    button: 'left' (default), 'right' or 'middle'. double=True performs a
    double-click. Works on normal windows; elevated windows reject it unless
    this server runs elevated.
    """
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    _check_bounds(x, y)
    down, up = _BUTTON_FLAGS[button]
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    for i in range(2 if double else 1):
        _mouse_event(down)
        time.sleep(0.06)
        _mouse_event(up)
        if i == 0 and double:
            time.sleep(0.09)
    _audit("click", {"x": x, "y": y, "button": button, "double": double})
    return f"clicked ({x}, {y}) {button}{'+double' if double else ''}"


@server.tool()
@safe
def move(x: int, y: int) -> str:
    """Move the cursor to (x, y) without clicking."""
    _check_bounds(x, y)
    user32.SetCursorPos(int(x), int(y))
    return f"moved to ({x}, {y})"


@server.tool()
@safe
def scroll(x: int, y: int, amount: int) -> str:
    """Scroll the mouse wheel at (x, y); cursor moves there first.

    amount is in wheel ticks: positive scrolls up, negative scrolls down
    (e.g. -3 scrolls three ticks down).
    """
    _check_bounds(x, y)
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    _mouse_event(MOUSEEVENTF_WHEEL, int(amount) * 120)
    _audit("scroll", {"x": x, "y": y, "amount": amount})
    return f"scrolled {amount} ticks at ({x}, {y})"


@server.tool()
@safe
def drag(x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> str:
    """Press and hold the left button at (x1, y1), drag to (x2, y2), release."""
    _check_bounds(x1, y1)
    _check_bounds(x2, y2)
    steps = max(2, min(int(steps), 100))
    user32.SetCursorPos(int(x1), int(y1))
    time.sleep(0.05)
    _mouse_event(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.08)
    for i in range(1, steps + 1):
        t = i / steps
        user32.SetCursorPos(int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t))
        time.sleep(0.025)
    time.sleep(0.05)
    _mouse_event(MOUSEEVENTF_LEFTUP)
    _audit("drag", {"from": [x1, y1], "to": [x2, y2]})
    return f"dragged ({x1}, {y1}) -> ({x2}, {y2})"


@server.tool()
@safe
def type_text(text: str) -> str:
    """Type text into the currently focused control using Unicode key events.

    Works with Chinese and other scripts. Place focus first (click, or
    focus_window) - this does not change focus itself.
    """
    if not text:
        raise ValueError("text is empty")
    for ch in text:
        _send(_unicode_pair(ch))
        time.sleep(0.015)
    _audit("type_text", {"text": text, "len": len(text)})
    return f"typed {len(text)} characters"


@server.tool()
@safe
def press_key(keys: str) -> str:
    """Press a key or key combination.

    Examples: 'enter', 'esc', 'tab', 'space', 'delete', 'f5', 'up',
    'ctrl+c', 'alt+tab', 'win+r', 'ctrl+shift+esc'. Modifiers (ctrl, alt,
    shift, win) are held while the final key is pressed, then released.
    """
    parts = [p for p in keys.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"empty key combo: {keys!r}")
    mods = [_resolve_key(p) for p in parts[:-1]]
    main = _resolve_key(parts[-1])
    inputs = [_key(vk) for vk in mods]
    inputs.append(_key(main))
    inputs.append(_key(main, up=True))
    inputs.extend(_key(vk, up=True) for vk in reversed(mods))
    _send(inputs)
    _audit("press_key", {"keys": keys})
    return f"pressed {keys}"


@server.tool()
@safe
def window_list() -> str:
    """List visible windows: title, pid, rectangle [left, top, right, bottom],
    and which one is currently in the foreground."""
    fg = user32.GetForegroundWindow()
    rows = []

    def cb(hwnd, title):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        rows.append(
            {
                "title": title,
                "pid": pid.value,
                "rect": [r.left, r.top, r.right, r.bottom],
                "foreground": hwnd == fg,
            }
        )

    _enum_windows(cb)
    return json.dumps(rows, ensure_ascii=False, indent=2)


@server.tool()
@safe
def focus_window(title: str, restore: bool = False, maximize: bool = False) -> str:
    """Bring the window whose title contains `title` (case-insensitive) to the
    foreground. restore/maximize adjust the window state before focusing."""
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list() to see what is open")
    # Alt-release hack: Windows grants foreground permission when it believes
    # the Alt key was released by the user.
    user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
    user32.ShowWindow(wintypes.HWND(hwnd), SW_MAXIMIZE if maximize else (SW_RESTORE if restore else SW_SHOW))
    ok = user32.SetForegroundWindow(wintypes.HWND(hwnd))
    _audit("focus_window", {"title": title, "hwnd": hwnd, "ok": bool(ok)})
    return f"focused window {title!r} (hwnd={hwnd}, SetForegroundWindow={'ok' if ok else 'blocked'})"


@server.tool()
@safe
def set_window_rect(title: str, x: int, y: int, width: int, height: int) -> str:
    """Move/resize the window whose title contains `title` to (x, y, width, height).

    Coordinates are physical pixels of the virtual desktop (per-monitor DPI
    aware), so a window can be placed on any monitor. Z-order is left
    unchanged. Useful to park a target window on the primary monitor before
    dexter_act() captures it.
    """
    hwnd = _find_window(title)
    if hwnd is None:
        raise ValueError(f"no visible window matching {title!r}; use window_list() to see what is open")
    # A maximized window ignores SetWindowPos sizes, and the restore animation
    # overrides an immediate SetWindowPos: un-maximize and let it settle first.
    if user32.IsZoomed(wintypes.HWND(hwnd)):
        user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
        time.sleep(0.35)
    SWP_NOZORDER = 0x0004
    SWP_SHOWWINDOW = 0x0040  # not SW_SHOW: 5 == SWP_NOSIZE|SWP_NOZORDER!
    ok = user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(0),
        int(x), int(y), int(width), int(height), SWP_NOZORDER | SWP_SHOWWINDOW,
    )
    time.sleep(0.2)
    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    _audit(
        "set_window_rect",
        {"title": title, "hwnd": hwnd, "rect": [x, y, width, height],
         "actual": [r.left, r.top, r.right - r.left, r.bottom - r.top], "ok": bool(ok)},
    )
    return (
        f"set window {title!r} to ({r.left}, {r.top}, {r.right - r.left}, {r.bottom - r.top}) "
        f"(SetWindowPos={'ok' if ok else 'failed'})"
    )


@server.tool()
@safe
def cursor_pos() -> str:
    """Current cursor position in physical pixels."""
    cx, cy = _get_cursor_pos()
    return f"cursor at ({cx}, {cy})"


@server.tool()
@safe
def system_info() -> str:
    """Screen layout, DPI awareness, elevation state and cursor position.

    elevation=false means this server process is NOT elevated, so it cannot
    inject input into admin/high-integrity windows (UIPI).
    """
    vx, vy, vw, vh = _virtual_rect()
    cx, cy = _get_cursor_pos()
    return json.dumps(
        {
            "virtual_desktop": {"x": vx, "y": vy, "width": vw, "height": vh},
            "primary_monitor": {
                "width": user32.GetSystemMetrics(0),
                "height": user32.GetSystemMetrics(1),
            },
            "cursor": [cx, cy],
            "dpi_awareness": _dpi_awareness(),
            "elevated": _is_elevated(),
        },
        indent=2,
    )


@server.tool()
@safe
def dexter_act(
    instruction: str,
    window: str = "",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    cursor_x: int | None = None,
    cursor_y: int | None = None,
    type_after: str = "",
    press_enter: bool = False,
    max_seconds: float = 30.0,
) -> str:
    """Let the local Dexter-1 0.8B VLA model locate and click for you.

    This is the DEFAULT way to click something you identified visually. Do
    NOT compute pixel coordinates from a screenshot yourself - pass a short
    mouse instruction ("Click the File menu.", "Click the Submit button.")
    and this tool finds the target with the local 0.8B model and executes
    the gesture (left/right click, scroll, move). Keyboard input stays with
    press_key/type_text.

    Capture region: `window` (title substring) focuses that window and
    captures a 1280x800 box anchored at its top-left; explicit x/y/width/
    height captures a 1280x800 box centered on that area; otherwise the
    primary screen's top-left. The box may sit on any monitor (negative
    coordinates too) and is always slid back inside the virtual desktop.
    The served 1280x800 size passes the Dexter server's fit_view untouched,
    so the reported capture is exactly what the model saw. If the window is
    bigger than the box and the target lies outside it, pass x/y/width/
    height around the target instead.
    type_after / press_enter type text after the click.
    """
    area = (x, y, width, height)
    max_seconds = max(5.0, min(float(max_seconds), 120.0))
    if window and any(v is not None for v in area):
        raise ValueError("pass either window= or x/y/width/height, not both")
    if not window and any(v is not None for v in area) and not all(v is not None for v in area):
        raise ValueError("x/y/width/height must be given together")
    if not instruction.strip():
        raise ValueError("instruction is empty")
    # Cheap validation before the 35-55s cold start: a typo in the window
    # title must fail immediately, not after the model has been loaded.
    if window and _find_window(window) is None:
        raise ValueError(f"no visible window matching {window!r}; use window_list()")

    if not os.path.exists(DEXTER_PYTHON) or not os.path.exists(DEXTER_DRIVER):
        raise ToolError(f"Dexter-1 driver/venv not found under {DEXTER_SERVER_DIR}")
    global _dexter_last_use
    _ensure_dexter_server()
    vx, vy, vw, vh = _virtual_rect()
    w, h = min(DEXTER_CAPTURE_W, vw), min(DEXTER_CAPTURE_H, vh)
    if w <= 0 or h <= 0:
        raise ValueError("the virtual desktop is smaller than the capture grid")

    def _place(ax: int, ay: int) -> tuple[int, int]:
        """Slide the w x h capture box so it contains (ax, ay), on desktop."""
        return min(max(ax, vx), vx + vw - w), min(max(ay, vy), vy + vh - h)

    if window:
        hwnd = _find_window(window)
        if hwnd is None:
            raise ValueError(f"no visible window matching {window!r}; use window_list()")
        if user32.IsIconic(wintypes.HWND(hwnd)):
            # A minimized window has no rendered content; restore before the
            # capture or the model sees the desktop behind it.
            user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
            time.sleep(0.35)
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        if not _focus_only(hwnd):
            time.sleep(0.1)
            if not _focus_only(hwnd):
                raise ToolError(
                    f"could not bring {window!r} to the foreground (SetForegroundWindow "
                    "refused); click the window once or focus it manually, then retry"
                )
        time.sleep(0.25)
        # Anchor at the window's top-left (menus/tabs/toolbars live there) and
        # slide the box back onto the desktop. Works on any monitor: the
        # served-size capture passes fit_view unchanged wherever it sits.
        cx, cy = _place(r.left, r.top)
    elif all(v is not None for v in (x, y, width, height)):
        # Center the served-size box on the requested area, then clip.
        cx, cy = _place(int(x) + (int(width) - w) // 2, int(y) + (int(height) - h) // 2)
    else:
        cx, cy = _place(0, 0)

    if not os.path.exists(DEXTER_DRIVER):
        raise ToolError(
            f"dexter driver not found at {DEXTER_DRIVER} - dexter_act needs the Dexter-1 "
            "driver script; set WINCONTROL_DEXTER_DRIVER (see README)"
        )
    if not os.path.exists(DEXTER_PYTHON):
        raise ToolError(
            f"dexter venv python not found at {DEXTER_PYTHON} - set WINCONTROL_DEXTER_PYTHON "
            "to the interpreter of your dexter/server venv (see README)"
        )

    os.makedirs(DEXTER_RUNS, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    prefix = os.path.join(DEXTER_RUNS, f"run_{stamp}")
    argv = [
        DEXTER_PYTHON, DEXTER_DRIVER,
        "--instruction", instruction,
        "--wanted", f"{w}x{h}",
        "--capture-x", str(cx), "--capture-y", str(cy),
        "--max-seconds", str(max_seconds),
        "--out", prefix,
    ]
    if cursor_x is not None and cursor_y is not None:
        argv += ["--cursor-x", str(cursor_x), "--cursor-y", str(cursor_y)]
    if type_after:
        argv += ["--type-after", type_after]
    if press_enter:
        argv.append("--press-enter")
    try:
        # The driver's warmup waits up to 180s on the websocket; leave room for
        # that plus the gesture loop, or the parent kills a healthy run.
        subprocess_timeout = max(max_seconds + 240, 300)
        try:
            proc = subprocess.run(
                argv,
                cwd=DEXTER_SERVER_DIR,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=subprocess_timeout,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"Dexter-1 did not finish within {subprocess_timeout}s")
        result = None
        for line in (proc.stdout or "").splitlines():
            if line.startswith("RESULT_JSON "):
                result = json.loads(line[len("RESULT_JSON "):])
        if result is None:
            tail = (proc.stderr or proc.stdout or "")[-400:]
            raise ToolError(f"dexter_driver exited {proc.returncode} without RESULT_JSON: {tail}")
        _audit(
            "dexter_act",
            {
                "instruction": instruction,
                "window": window,
                "capture": [cx, cy, w, h],
                "executed": result.get("executed"),
                "finished": result.get("finished"),
            },
        )
        return json.dumps(result, ensure_ascii=False)
    finally:
        # The idle countdown starts when the last call FINISHES, so a long
        # gesture never counts against the 10 minutes.
        _dexter_last_use = time.time()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    # Point fd 2 at a log file before serving: SDK logs (and any stray stderr
    # write) then land in server_stderr.log instead of the parent's stderr
    # pipe, so a full pipe buffer can never stall the event loop.
    err_log = None
    try:
        err_log = open(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "server_stderr.log"),
            "a",
            encoding="utf-8",
        )
        os.dup2(err_log.fileno(), 2)
    except OSError:
        pass
    try:
        server.run(transport="stdio")
    finally:
        if err_log is not None:
            err_log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())