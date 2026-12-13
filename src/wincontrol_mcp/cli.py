"""Command-line front end for wincontrol_mcp.

The MCP server exposes these same functions over stdio; this CLI lets an agent
that cannot register a local MCP server (or a plain terminal) drive the same
code with one shell command. Examples:

    python -m wincontrol_mcp info
    python -m wincontrol_mcp windows
    python -m wincontrol_mcp shot --window "Notepad" --out shot.png
    python -m wincontrol_mcp dexter "Click the File menu." --window "Notepad++"
    python -m wincontrol_mcp click 120 340 --double
    python -m wincontrol_mcp type "hello"
    python -m wincontrol_mcp key "ctrl+c"

Mutating commands are audited into actions.log, exactly like the MCP path.
dexter_act keeps its on-demand load / 10-minute idle stop behaviour.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time

from wincontrol_mcp import server
from wincontrol_mcp.win32.input import cursor_pos as input_cursor_pos


def _print(value) -> None:
    if isinstance(value, str):
        print(value)
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2))


def _cmd_shot(args) -> None:
    items = server.screenshot(
        x=args.x,
        y=args.y,
        width=args.width,
        height=args.height,
        window=args.window,
        max_side=args.max_side,
        fmt=args.fmt,
        quality=args.quality,
    )
    for item in items:
        data = getattr(item, "data", None)
        if data is not None:
            ext = "jpg" if args.fmt == "jpeg" else "png"
            path = args.out or time.strftime("shot_%Y%m%d_%H%M%S.") + ext
            path = os.path.abspath(path)
            with open(path, "wb") as fh:
                fh.write(base64.b64decode(data))
            _print({"path": path, "mime": getattr(item, "mime_type", "")})
        else:
            print(getattr(item, "text", item))


def _cmd_dexter(args) -> None:
    area = (args.x, args.y, args.width, args.height)
    if any(v is not None for v in area) and not all(v is not None for v in area):
        raise SystemExit("dexter --x/--y/--width/--height must be given together")
    out = server.dexter_act(
        args.instruction,
        window=args.window,
        x=args.x,
        y=args.y,
        width=args.width,
        height=args.height,
        cursor_x=args.cursor_x,
        cursor_y=args.cursor_y,
        type_after=args.type_after,
        press_enter=args.press_enter,
        max_seconds=args.max_seconds,
    )
    _print(out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wincontrol", description="wincontrol_mcp CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    info = sub.add_parser("info", help="screen layout, DPI, elevation, integrity, cursor")
    info.add_argument("--relaunch", action="store_true",
                      help="ask UAC to relaunch this command elevated")
    sub.add_parser("windows", help="visible windows: title, pid, rect, foreground")
    sub.add_parser("cursor", help="current cursor position")

    shot = sub.add_parser("shot", help="capture to an image file")
    shot.add_argument("--window", default="")
    shot.add_argument("--x", type=int)
    shot.add_argument("--y", type=int)
    shot.add_argument("--width", type=int)
    shot.add_argument("--height", type=int)
    shot.add_argument("--max-side", type=int, default=0)
    shot.add_argument("--fmt", choices=["png", "jpeg"], default="png")
    shot.add_argument("--quality", type=int, default=90)
    shot.add_argument("--out", default="")

    dex = sub.add_parser("dexter", help="let the local Dexter-1 0.8B model locate and click")
    dex.add_argument("instruction")
    dex.add_argument("--window", default="")
    dex.add_argument("--x", type=int)
    dex.add_argument("--y", type=int)
    dex.add_argument("--width", type=int)
    dex.add_argument("--height", type=int)
    dex.add_argument("--cursor-x", type=int)
    dex.add_argument("--cursor-y", type=int)
    dex.add_argument("--type-after", default="")
    dex.add_argument("--press-enter", action="store_true")
    dex.add_argument("--max-seconds", type=float, default=30.0)

    click = sub.add_parser("click", help="click an exact known point")
    click.add_argument("x", type=int)
    click.add_argument("y", type=int)
    click.add_argument("--button", choices=["left", "right", "middle"], default="left")
    click.add_argument("--double", action="store_true")

    move = sub.add_parser("move")
    move.add_argument("x", type=int)
    move.add_argument("y", type=int)

    scroll = sub.add_parser("scroll", help="scroll at the current cursor position")
    scroll.add_argument("amount", type=int, help="clicks; positive up, negative down")

    drag = sub.add_parser("drag")
    for name in ("x1", "y1", "x2", "y2"):
        drag.add_argument(name, type=int)

    typ = sub.add_parser("type")
    typ.add_argument("text")

    key = sub.add_parser("key")
    key.add_argument("combo")

    focus = sub.add_parser("focus")
    focus.add_argument("title")
    focus.add_argument("--restore", action="store_true")
    focus.add_argument("--maximize", action="store_true")

    swr = sub.add_parser("set-rect")
    swr.add_argument("title")
    swr.add_argument("x", type=int)
    swr.add_argument("y", type=int)
    swr.add_argument("width", type=int)
    swr.add_argument("height", type=int)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "info":
            print(server.system_info("relaunch_elevated" if args.relaunch else "info"))
        elif args.cmd == "windows":
            print(server.window_list())
        elif args.cmd == "cursor":
            print(server.cursor_pos())
        elif args.cmd == "shot":
            _cmd_shot(args)
        elif args.cmd == "dexter":
            _cmd_dexter(args)
        elif args.cmd == "click":
            print(server.click(args.x, args.y, button=args.button, double=args.double))
        elif args.cmd == "move":
            print(server.move(args.x, args.y))
        elif args.cmd == "scroll":
            cx, cy = input_cursor_pos()
            print(server.scroll(cx, cy, args.amount))
        elif args.cmd == "drag":
            print(server.drag(args.x1, args.y1, args.x2, args.y2))
        elif args.cmd == "type":
            print(server.type_text(args.text))
        elif args.cmd == "key":
            print(server.press_key(args.combo))
        elif args.cmd == "focus":
            print(server.focus_window(args.title, restore=args.restore, maximize=args.maximize))
        elif args.cmd == "set-rect":
            print(server.set_window_rect(args.title, args.x, args.y, args.width, args.height))
        else:  # pragma: no cover
            raise SystemExit(f"unknown command {args.cmd}")
    except Exception as exc:  # surface tool errors like the MCP layer does
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
