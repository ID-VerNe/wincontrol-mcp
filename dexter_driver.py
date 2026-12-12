"""Closed-loop Windows driver for a locally served Dexter-1.

One invocation = one instruction: the model looks at the captured screen region
and the driver executes whatever mouse gesture it predicts (move / click /
right click / scroll). It stops after the first gesture chunk that clicks or
scrolls, then saves before/after screenshots so the planner (the agent) can
decide the next instruction.

Run with the dexter/server venv interpreter (it provides the dependencies:
websockets, vla_protocol, Pillow). The wincontrol MCP server invokes this
script automatically for its dexter_act tool; standalone use looks like:

    <dexter>/server/.venv/Scripts/python.exe dexter_driver.py --instruction "Click ..." --out shots\\step1
"""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import queue
import sys
import threading
import time
from ctypes import wintypes

from PIL import Image, ImageDraw, ImageGrab
from websockets.sync.client import connect

from vla_protocol import messages as thin

user32 = ctypes.windll.user32
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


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


KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D


def send_inputs(inputs: list[INPUT]) -> None:
    array = (INPUT * len(inputs))(*inputs)
    n = user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise OSError(
            f"SendInput accepted {n}/{len(inputs)} events "
            f"(lastError={ctypes.windll.kernel32.GetLastError()})"
        )


def key_event(vk: int, flags: int = 0) -> INPUT:
    return INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)))


def type_text(text: str) -> None:
    for char in text:
        # UTF-16 code units: chars outside the BMP (emoji, rare CJK) need the
        # surrogate pair, or wScan (a WORD) truncates them.
        raw = char.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            code = int.from_bytes(raw[i:i + 2], "little")
            send_inputs(
                [
                    INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=None))),
                    INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=None))),
                ]
            )
        time.sleep(0.02)


def press_enter() -> None:
    send_inputs([key_event(VK_RETURN), key_event(VK_RETURN, KEYEVENTF_KEYUP)])


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def primary_screen() -> tuple[int, int]:
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def virtual_screen() -> tuple[int, int, int, int]:
    """Virtual desktop rect across all monitors (may start at negative x/y)."""
    return (
        user32.GetSystemMetrics(76),  # SM_XVIRTUALSCREEN
        user32.GetSystemMetrics(77),  # SM_YVIRTUALSCREEN
        user32.GetSystemMetrics(78),  # SM_CXVIRTUALSCREEN
        user32.GetSystemMetrics(79),  # SM_CYVIRTUALSCREEN
    )


def cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def find_window(part: str) -> int | None:
    found: list[int] = []

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if part.lower() in buf.value.lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found[0] if found else None


def process_awareness() -> int:
    """0 unaware, 1 system aware, 2 per-monitor aware."""
    try:
        value = ctypes.c_int()
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))
        return value.value
    except Exception:
        return 0


def focus_window(hwnd: int, maximize: bool = False) -> None:
    """Activate the window, optionally maximizing it.

    SW_RESTORE returns a maximized window to its pre-maximized rect, which can
    move WorkBuddy away from the captured screen region. Use SW_MAXIMIZE when
    the window should stay full-screen.
    """
    user32.ShowWindow(wintypes.HWND(hwnd), 3 if maximize else 9)
    user32.SetForegroundWindow(wintypes.HWND(hwnd))


def fit_window(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """Resize to w x h physical pixels.

    A system-DPI-aware Python process gets logical coordinates in SetWindowPos,
    so on a 125% display a 1280x800 request becomes a 1600x1000 window and the
    capture crops it. Divide by the window's DPI scale in that case.
    """
    scale = 1.0
    if process_awareness() != 2:
        try:
            dpi = user32.GetDpiForWindow(hwnd)
            if dpi:
                scale = dpi / 96.0
        except Exception:
            scale = 1.0
    user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(HWND_TOPMOST),
        x, y, round(w / scale), round(h / scale), SWP_SHOWWINDOW,
    )
    focus_window(hwnd)


def is_topmost(hwnd: int) -> bool:
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
    return bool(style & WS_EX_TOPMOST)


def drop_topmost(hwnd: int, was_topmost: bool = False) -> None:
    user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(HWND_TOPMOST if was_topmost else HWND_NOTOPMOST),
        0, 0, 0, 0, 0x0001 | 0x0002,
    )


def grab_jpeg(
    rect: thin.Rect, quality: int = 90,
    marker: tuple[int, int] | None = None,
    box: tuple[int, int, int, int] | None = None,
) -> tuple[bytes, Image.Image]:
    img = ImageGrab.grab(
        bbox=(rect.x, rect.y, rect.x + rect.w, rect.y + rect.h), all_screens=True
    )
    if img.size != (rect.w, rect.h):
        img = img.resize((rect.w, rect.h))
    if img.mode != "RGB":
        img = img.convert("RGB")
    if box:
        x0, y0, x1, y1 = box
        ImageDraw.Draw(img).rectangle(
            [x0 - rect.x, y0 - rect.y, x1 - rect.x, y1 - rect.y],
            outline=(255, 0, 0), width=3,
        )
    if marker:
        mx, my = marker
        r = 12
        ImageDraw.Draw(img).ellipse(
            [mx - rect.x - r, my - rect.y - r, mx - rect.x + r, my - rect.y + r],
            fill=(255, 0, 0), outline=(255, 255, 255), width=2,
        )
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), img


def norm_of(point: tuple[int, int], rect: thin.Rect) -> tuple[float, float]:
    x = max(0.0, min(1.0, (point[0] - rect.x) / rect.w))
    y = max(0.0, min(1.0, (point[1] - rect.y) / rect.h))
    return x, y


class Client:
    def __init__(self, ws):
        self.ws = ws

    def send(self, message: thin.Message) -> None:
        self.ws.send(thin.encode(message))

    def receive(self, timeout: float = 30.0) -> thin.Message:
        return thin.decode(self.ws.recv(timeout=timeout))


def recv_until(client: Client, kinds: tuple[type, ...], timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    got = []
    while time.monotonic() < deadline:
        message = client.receive(timeout=max(0.1, deadline - time.monotonic()))
        got.append(message)
        if isinstance(message, kinds):
            return message, got
    raise TimeoutError(f"waited for {kinds}, last: {[type(m).__name__ for m in got[-5:]]}")


class Receiver(threading.Thread):
    """Reads websocket messages continuously so frame pacing never drops them."""

    def __init__(self, ws):
        super().__init__(daemon=True)
        self.ws = ws
        self.messages: queue.Queue = queue.Queue()
        self.closed = False

    def run(self) -> None:
        try:
            while True:
                self.messages.put(thin.decode(self.ws.recv()))
        except Exception:
            self.closed = True

    def drain(self) -> list[thin.Message]:
        out: list[thin.Message] = []
        while True:
            try:
                out.append(self.messages.get_nowait())
            except queue.Empty:
                return out


def click_at(x: int, y: int, right: bool = False) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.06)
    user32.mouse_event(MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def wheel_at(x: int, y: int, scroll: float) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(round(scroll * 120)), 0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws")
    parser.add_argument("--instruction", required=True)
    parser.add_argument("--wanted", default="1280x800")
    parser.add_argument("--capture-x", type=int, default=0)
    parser.add_argument("--capture-y", type=int, default=0)
    parser.add_argument("--cursor-x", type=int, default=None)
    parser.add_argument("--cursor-y", type=int, default=None)
    parser.add_argument("--marker-x", type=int, default=None)
    parser.add_argument("--marker-y", type=int, default=None)
    parser.add_argument("--marker-box", default=None)
    parser.add_argument("--fit-title", default=None)
    parser.add_argument("--focus-title", default=None)
    parser.add_argument("--maximize", action="store_true")
    parser.add_argument("--click-x", type=int, default=None)
    parser.add_argument("--click-y", type=int, default=None)
    parser.add_argument("--out", default=None, help="prefix for pre/post screenshots")
    parser.add_argument("--max-seconds", type=float, default=30.0)
    parser.add_argument("--fps", type=float, default=20.0)
    parser.add_argument("--type-after", default=None, help="type this text after a click")
    parser.add_argument("--press-enter", action="store_true")
    args = parser.parse_args()

    enable_dpi_awareness()
    vx, vy, vw, vh = virtual_screen()
    try:
        ww, wh = (int(v) for v in args.wanted.lower().split("x"))
    except (TypeError, ValueError):
        print(f"RESULT_JSON {json.dumps({'error': f'invalid --wanted {args.wanted!r}; expected WxH'})}")
        return 4
    if ww <= 0 or wh <= 0:
        print(f"RESULT_JSON {json.dumps({'error': f'invalid --wanted size {ww}x{wh}'})}")
        return 4
    # The capture box may sit on any monitor, negative coordinates included;
    # slide it back inside the virtual desktop if the caller overshot.
    ww, wh = min(ww, vw), min(wh, vh)
    capture_x = min(max(args.capture_x, vx), vx + vw - ww)
    capture_y = min(max(args.capture_y, vy), vy + vh - wh)
    display = thin.Rect(vx, vy, vw, vh)
    wanted = thin.Rect(capture_x, capture_y, ww, wh)

    hwnd = None
    was_topmost = False
    if args.fit_title:
        hwnd = find_window(args.fit_title)
        if hwnd is None:
            print(f"RESULT_JSON {json.dumps({'error': f'window not found: {args.fit_title}'})}")
            return 4
        was_topmost = is_topmost(hwnd)
        fit_window(hwnd, 0, 0, wanted.w, wanted.h)
        time.sleep(0.5)
    elif args.focus_title:
        hwnd = find_window(args.focus_title)
        if hwnd is None:
            print(f"RESULT_JSON {json.dumps({'error': f'window not found: {args.focus_title}'})}")
            return 4
        focus_window(hwnd, maximize=args.maximize)
        time.sleep(0.3)

    if args.click_x is not None and args.click_y is not None:
        if not (vx <= args.click_x < vx + vw and vy <= args.click_y < vy + vh):
            print(f"RESULT_JSON {json.dumps({'error': f'click point ({args.click_x}, {args.click_y}) is outside the virtual desktop'})}")
            return 4
        shot_before = f"{args.out}_before.png" if args.out else None
        shot_after = f"{args.out}_after.png" if args.out else None
        _, pre_image = grab_jpeg(wanted)
        if shot_before:
            pre_image.save(shot_before)
        click_at(args.click_x, args.click_y)
        time.sleep(1.2)
        _, post_image = grab_jpeg(wanted)
        if shot_after:
            post_image.save(shot_after)
        print("RESULT_JSON " + json.dumps({
            "mode": "direct_click",
            "capture": [wanted.x, wanted.y, wanted.w, wanted.h],
            "executed": [{"gesture": "left_click", "x": args.click_x, "y": args.click_y}],
            "finished": True,
            "before": shot_before,
            "after": shot_after,
        }))
        return 0

    ws = connect(args.url, max_size=None, open_timeout=30)
    client = Client(ws)
    pre_image = None
    shot_before = f"{args.out}_before.png" if args.out else None
    shot_after = f"{args.out}_after.png" if args.out else None
    executed: list[dict] = []
    actions_seen = 0
    acks = 0
    sent = 0
    inference: list[float] = []
    statuses: list[str] = []
    try:
        client.send(thin.ConfigMessage("0.1.0", thin.Platform.LINUX))
        server_config = recv_until(client, (thin.ServerConfigMessage,))[0]
        stride = server_config.image_schedule.request_stride

        client.send(thin.ViewMessage(display, wanted))
        reply = recv_until(client, (thin.ViewSetMessage, thin.ViewRefusedMessage))[0]
        if isinstance(reply, thin.ViewRefusedMessage):
            print(f"RESULT_JSON {json.dumps({'error': 'view refused: ' + reply.reason})}")
            return 2
        capture = reply.capture

        marker = None
        if args.marker_x is not None and args.marker_y is not None:
            marker = (args.marker_x, args.marker_y)
        box = None
        if args.marker_box:
            box = tuple(int(v) for v in args.marker_box.split(","))

        if args.cursor_x is not None and args.cursor_y is not None:
            user32.SetCursorPos(int(args.cursor_x), int(args.cursor_y))
            time.sleep(0.2)

        jpeg, pre_image = grab_jpeg(capture, marker=marker, box=box)
        if shot_before:
            pre_image.save(shot_before)
        client.send(thin.WarmupMessage(jpeg))
        recv_until(client, (thin.SignalMessage,), timeout=180)

        client.send(thin.SessionMessage(thin.MessageType.SESSION_BEGIN, "auto"))
        recv_until(client, (thin.SessionMessage,), timeout=60)
        client.send(thin.InstructionMessage("auto", args.instruction, 0))
        receiver = Receiver(ws)
        receiver.start()

        started = time.perf_counter()
        next_frame = started
        finished = False
        while time.perf_counter() - started < args.max_seconds and not finished:
            if receiver.closed and receiver.messages.empty():
                print(f"RESULT_JSON {json.dumps({'error': 'dexter websocket closed while waiting for actions'})}")
                return 2
            now = time.perf_counter()
            if now < next_frame:
                time.sleep(min(0.01, next_frame - now))
                continue
            jpeg, pre_image = grab_jpeg(capture, marker=marker, box=box)
            state = (*norm_of(cursor_pos(), capture), 0.0, 0.0, 0.0)
            t = time.perf_counter() - started
            client.send(
                thin.ObsMessage("auto", jpeg, state, sent, t, sent % stride == 0)
            )
            sent += 1
            next_frame += 1.0 / args.fps

            for message in receiver.drain():
                if isinstance(message, thin.ObsAckMessage):
                    acks += 1
                elif isinstance(message, thin.ActionsMessage):
                    actions_seen += 1
                    inference.append(message.inference_ms)
                    if message.step_status:
                        statuses.append(message.step_status.value)
                    clicked = False
                    for r, row in enumerate(message.rows):
                        x, y, left, right, scroll = row
                        sx = round(capture.x + max(0.0, min(1.0, x)) * capture.w)
                        sy = round(capture.y + max(0.0, min(1.0, y)) * capture.h)
                        if left >= 0.5:
                            click_at(sx, sy)
                            executed.append({"gesture": "left_click", "row": r, "x": sx, "y": sy})
                            clicked = True
                        elif right >= 0.5:
                            click_at(sx, sy, right=True)
                            executed.append({"gesture": "right_click", "row": r, "x": sx, "y": sy})
                            clicked = True
                        elif abs(scroll) >= 0.5:
                            wheel_at(sx, sy, scroll)
                            executed.append({"gesture": "scroll", "row": r, "x": sx, "y": sy, "value": scroll})
                            clicked = True
                        else:
                            inside = capture.x <= sx < capture.x + capture.w and capture.y <= sy < capture.y + capture.h
                            if inside:
                                user32.SetCursorPos(int(sx), int(sy))
                                executed.append({"gesture": "move", "row": r, "x": sx, "y": sy})
                    if clicked:
                        finished = True
                        break

        if finished:
            if args.type_after:
                time.sleep(0.4)
                type_text(args.type_after)
                time.sleep(0.2)
            if args.press_enter:
                time.sleep(0.2)
                press_enter()
            time.sleep(0.6)

        time.sleep(0.6)
        _, after_image = grab_jpeg(capture)
        if shot_after:
            after_image.save(shot_after)

        client.send(thin.SessionMessage(thin.MessageType.SESSION_END, "auto"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(isinstance(m, thin.SessionMessage) for m in receiver.drain()):
                break
            time.sleep(0.05)

        result = {
            "instruction": args.instruction,
            "capture": [capture.x, capture.y, capture.w, capture.h],
            "sent": sent,
            "acks": acks,
            "action_chunks": actions_seen,
            "executed": executed,
            "inference_ms": inference,
            "statuses": statuses,
            "finished": finished,
            "elapsed_s": round(time.perf_counter() - started, 2),
            "before": shot_before,
            "after": shot_after,
        }
        print("RESULT_JSON " + json.dumps(result))
        return 0 if any(e["gesture"] in ("left_click", "right_click", "scroll") for e in executed) else 3
    finally:
        try:
            ws.close()
        except Exception:
            pass
        if hwnd is not None:
            drop_topmost(hwnd, was_topmost)


if __name__ == "__main__":
    sys.exit(main())
