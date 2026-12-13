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

When executed as a script, the ``src/`` directory of the checkout is added to
sys.path so the shared wincontrol_mcp.win32 primitives import cleanly.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import queue
import sys
import threading
import time
from ctypes import wintypes

if __package__ in (None, ""):
    # Script mode: make ``src/`` importable (this file lives at src/wincontrol_mcp/dexter/).
    _SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _SRC not in sys.path:
        sys.path.insert(0, _SRC)

from PIL import Image, ImageDraw, ImageGrab  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

from vla_protocol import messages as thin  # noqa: E402

from wincontrol_mcp.win32.dpi import (  # noqa: E402
    enable_dpi_awareness,
    process_awareness,
    virtual_screen,
)
from wincontrol_mcp.win32.input import (  # noqa: E402
    click_at,
    cursor_pos,
    press_enter,
    type_text,
    wheel_at,
)
from wincontrol_mcp.win32.structures import (  # noqa: E402
    HWND_TOPMOST,
    SWP_SHOWWINDOW,
    user32,
)
from wincontrol_mcp.win32.window import (  # noqa: E402
    find_window,
    focus_window,
    is_topmost,
    set_topmost,
)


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


BLOCKED_STATUSES = {"impossible", "none"}


def is_blocked(status: str) -> bool:
    """The model cannot see the target; its action rows are guesses."""
    return (status or "").strip().lower() in BLOCKED_STATUSES


def click_keep(x: int, y: int, right: bool = False) -> None:
    """Click without leaving the physical cursor at the target."""
    before = cursor_pos()
    click_at(x, y, right=right)
    user32.SetCursorPos(before[0], before[1])


def wheel_keep(x: int, y: int, value: float) -> None:
    """Scroll without leaving the physical cursor at the target."""
    before = cursor_pos()
    wheel_at(x, y, value)
    user32.SetCursorPos(before[0], before[1])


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
    parser.add_argument("--fail-fast-steps", type=int, default=8,
                        help="abort after N consecutive impossible/none steps")
    parser.add_argument("--dry-run", action="store_true",
                        help="return the model's planned targets without executing")
    parser.add_argument("--hold-cursor", action="store_true",
                        help="restore the physical cursor after each gesture")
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
    planned: list[dict] = []
    abort_reason: str | None = None
    consecutive_blocked = 0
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
        while (
            time.perf_counter() - started < args.max_seconds
            and not finished
            and abort_reason is None
        ):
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
                    step_status = message.step_status.value if message.step_status else ""
                    if step_status:
                        statuses.append(step_status)
                    blocked = is_blocked(step_status)
                    clicked = False
                    for r, row in enumerate(message.rows):
                        x, y, left, right, scroll = row
                        sx = round(capture.x + max(0.0, min(1.0, x)) * capture.w)
                        sy = round(capture.y + max(0.0, min(1.0, y)) * capture.h)
                        if left >= 0.5:
                            gesture = "left_click"
                        elif right >= 0.5:
                            gesture = "right_click"
                        elif abs(scroll) >= 0.5:
                            gesture = "scroll"
                        else:
                            gesture = "move"
                        if args.dry_run:
                            planned.append({
                                "gesture": gesture,
                                "row": r,
                                "x": sx,
                                "y": sy,
                                "value": scroll if gesture == "scroll" else None,
                            })
                            continue
                        if blocked:
                            # impossible/none means the model never saw the
                            # target; its rows are noise, so keep the real
                            # cursor still instead of sweeping the screen.
                            continue
                        if gesture == "left_click":
                            if args.hold_cursor:
                                click_keep(sx, sy)
                            else:
                                click_at(sx, sy)
                            executed.append({"gesture": gesture, "row": r, "x": sx, "y": sy})
                            clicked = True
                        elif gesture == "right_click":
                            if args.hold_cursor:
                                click_keep(sx, sy, right=True)
                            else:
                                click_at(sx, sy, right=True)
                            executed.append({"gesture": gesture, "row": r, "x": sx, "y": sy})
                            clicked = True
                        elif gesture == "scroll":
                            if args.hold_cursor:
                                wheel_keep(sx, sy, scroll)
                            else:
                                wheel_at(sx, sy, scroll)
                            executed.append({"gesture": gesture, "row": r, "x": sx, "y": sy,
                                             "value": scroll})
                            clicked = True
                        else:
                            inside = (capture.x <= sx < capture.x + capture.w
                                      and capture.y <= sy < capture.y + capture.h)
                            if inside and not args.hold_cursor:
                                user32.SetCursorPos(int(sx), int(sy))
                                executed.append({"gesture": "move", "row": r, "x": sx, "y": sy})
                    if args.dry_run:
                        finished = True
                        break
                    if clicked:
                        finished = True
                        break
                    if blocked:
                        consecutive_blocked += 1
                        if consecutive_blocked >= max(1, args.fail_fast_steps):
                            abort_reason = "target_outside_capture"
                            break
                    else:
                        consecutive_blocked = 0

        if finished and not args.dry_run:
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
            "dry_run": bool(args.dry_run),
            "planned": planned,
            "aborted": abort_reason,
            "consecutive_blocked": consecutive_blocked,
            "elapsed_s": round(time.perf_counter() - started, 2),
            "before": shot_before,
            "after": shot_after,
        }
        if abort_reason:
            last = statuses[-1] if statuses else "none"
            result["error"] = (
                f"target not found in the {capture.w}x{capture.h} capture box: "
                f"{consecutive_blocked} consecutive steps returned {last!r}; the target is "
                "probably outside the box - pass x/y/width/height around it, or use "
                "anchor='center'"
            )
        elif not finished:
            result["error"] = (
                f"no click within max_seconds={args.max_seconds}; the target may be outside "
                "the capture box"
            )
        print("RESULT_JSON " + json.dumps(result))
        return 0 if args.dry_run or any(
            e["gesture"] in ("left_click", "right_click", "scroll") for e in executed
        ) else 3
    finally:
        try:
            ws.close()
        except Exception:
            pass
        if hwnd is not None:
            set_topmost(hwnd, was_topmost)


if __name__ == "__main__":
    sys.exit(main())
