"""Dexter-1 server lifecycle: on-demand start, adoption and idle shutdown.

Kept out of server.py so the MCP tool definitions stay readable. The module owns
the DEXTER_* configuration, the pid file and the watchdog thread; server.py
calls ensure_server() before a dexter_act run and touch() when it finishes.
"""

from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import threading
import time
from ctypes import wintypes

from mcp.server.mcpserver.exceptions import ToolError

from win32_common import kernel32

_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)

# Dexter-1 closed-loop driver (bundled: dexter_driver.py next to this file).
# Optional: set WINCONTROL_DEXTER_SERVER_DIR / WINCONTROL_DEXTER_DRIVER /
# WINCONTROL_DEXTER_PYTHON to override. DEXTER_SERVER_DIR defaults to a
# `dexter` clone sitting next to this directory (../dexter/server).
DEXTER_SERVER_DIR = os.environ.get(
    "WINCONTROL_DEXTER_SERVER_DIR", os.path.join(_PARENT, "dexter", "server")
)
DEXTER_DRIVER = os.environ.get(
    "WINCONTROL_DEXTER_DRIVER", os.path.join(_HERE, "dexter_driver.py")
)
DEXTER_PYTHON = os.environ.get(
    "WINCONTROL_DEXTER_PYTHON", os.path.join(DEXTER_SERVER_DIR, ".venv", "Scripts", "python.exe")
)
DEXTER_RUNS = os.path.join(_HERE, "dexter_runs")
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


def touch() -> None:
    """Mark the server as used now (resets the idle countdown)."""
    global _dexter_last_use
    _dexter_last_use = time.time()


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


def ensure_server() -> None:
    """Start `dexter-server serve` on first use when nothing is listening.

    Without this, every dexter_act call fails with a bare websocket
    connection error after the machine reboots / the terminal that hosted the
    server closes - and the agent falls back to guessing click coordinates.
    A server started here is stopped by the idle watchdog after
    DEXTER_IDLE_STOP seconds without use, freeing its VRAM.
    """
    global _dexter_pid, _dexter_starting
    touch()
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
                    # Count idle time from readiness, not from before the ~55s
                    # load, or the watchdog would stop the server mid-startup.
                    touch()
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
