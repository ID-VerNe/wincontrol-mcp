"""Windows mouse & keyboard control, exposed as an MCP server.

Lets an AI agent see the screen and drive mouse/keyboard directly:

- dexter_act          hand a short mouse instruction to the local Dexter-1
                      0.8B VLA model, which locates and clicks for you
- screenshot          capture the desktop, a region, or a window via
                      PrintWindow (source="window", occlusion-safe)
- image_diff          pixel diff, changed ratio and union bbox
- window              list/focus/rect/state/close/to_monitor/tabs/activate_tab
- wait                open/closed/title polling
- ui                  UIA tree/find/click
- mouse               click/move/down/up/scroll/drag
- keys                press/send/hold/release/repeat
- type_text           Unicode text input (CJK-safe)
- clipboard           get/set CF_UNICODETEXT
- background          post click/menu/scroll into a window message queue
                      (physical cursor untouched, window not focused)
- system_info         virtual desktop, monitors/DPI, elevation, cursor

Coordinate space: physical pixels of the virtual desktop (the space
GetCursorPos reports). The process is per-monitor DPI aware, so DPI scaling
never skews coordinates. Every mutating action is appended to actions.log
under the runtime data directory as a JSON line (audit trail).

Elevation boundary: Windows UIPI blocks input injection into higher-integrity
windows (e.g. elevated Task Manager, UAC dialogs, admin apps). Every targeted
injection checks the target's token integrity level first and fails with a
clear error instead of silently sending input nowhere. system_info reports the
server's integrity; system_info(action="relaunch_elevated") opens a UAC prompt
for an elevated relaunch.

Optional Dexter-1 grounding (dexter_act) needs the Dexter VLA server plus a
driver script; point WINCONTROL_DEXTER_SERVER_DIR / WINCONTROL_DEXTER_DRIVER /
WINCONTROL_DEXTER_PYTHON at them (see README). All other tools work without it.

Run over stdio:  python -m wincontrol_mcp.server
OpenCode:        opencode mcp add wincontrol --global -- <python> -m wincontrol_mcp.server
"""

from __future__ import annotations

import base64
import functools
import io
import json
import os
import subprocess
import sys
import time
from datetime import datetime

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from PIL import ImageGrab

from wincontrol_mcp import uia as uia_mod
from wincontrol_mcp import vision as vision_mod
from wincontrol_mcp.audit import audit as _audit, text_payload as _text_payload
from wincontrol_mcp.config import EVIDENCE_DIR, SERVER_STDERR_LOG
from wincontrol_mcp.dexter.service import (
    DEXTER_CAPTURE_H,
    DEXTER_CAPTURE_W,
    DEXTER_DRIVER,
    DEXTER_PYTHON,
    DEXTER_RUNS,
    DEXTER_SERVER_DIR,
    ensure_server as _ensure_dexter_server,
    touch as _dexter_touch,
)
from wincontrol_mcp.win32 import background as background_mod
from wincontrol_mcp.win32 import clipboard as clipboard_mod
from wincontrol_mcp.win32.chrome import tab_activate as chrome_tab_activate
from wincontrol_mcp.win32.chrome import tab_list as chrome_tab_list
from wincontrol_mcp.win32.capture import encode_image as _encode_image
from wincontrol_mcp.win32.capture import print_window as _print_window
from wincontrol_mcp.win32.dpi import (
    enable_dpi_awareness,
    monitors,
    primary_screen,
    process_awareness,
    virtual_screen,
)
from wincontrol_mcp.win32.input import (
    cursor_pos as input_cursor_pos,
    is_key_token,
    key_event,
    press_enter as input_press_enter,
    resolve_key,
    send_inputs,
    type_text as input_type_text,
    wheel_at,
)
from wincontrol_mcp.win32.process import (
    current_integrity,
    is_elevated,
    process_image_path,
    process_integrity,
    terminate_process,
)
from wincontrol_mcp.wait import poll_until
from wincontrol_mcp.win32.structures import (
    INPUT,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    shell32,
    user32,
)
from wincontrol_mcp.win32.window import (
    dpi_scale,
    extended_frame_rect,
    find_window,
    focus_only,
    foreground_window,
    is_maximized,
    is_minimized,
    list_windows,
    post_close,
    set_window_rect as window_set_rect,
    set_window_state as window_set_state,
    show_window,
    window_candidates,
    window_class,
    window_pid,
    window_rect,
    window_state,
    window_title,
)

enable_dpi_awareness()

_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}



# ------------------------------------------------------------ input plumbing

def _send(inputs: list[INPUT]) -> None:
    send_inputs(inputs)


def _mouse_event(flag: int, data: int = 0) -> None:
    user32.mouse_event(flag, 0, 0, data, 0)


def _key(vk: int, up: bool = False) -> INPUT:
    return key_event(vk, up)


def _resolve_key(token: str) -> int:
    return resolve_key(token)


def _is_key_token(token: str) -> bool:
    return is_key_token(token)


def _combo_inputs(keys: str) -> list[INPUT]:
    """Build the down/up event list for one key or modifier combo."""
    parts = [p for p in keys.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"empty key combo: {keys!r}")
    mods = [_resolve_key(p) for p in parts[:-1]]
    main = _resolve_key(parts[-1])
    inputs = [_key(vk) for vk in mods]
    inputs.append(_key(main))
    inputs.append(_key(main, up=True))
    inputs.extend(_key(vk, up=True) for vk in reversed(mods))
    return inputs


_HELD_KEYS: dict[int, str] = {}


# ------------------------------------------------------------ screen / windows

def _check_bounds(x: int, y: int) -> None:
    vx, vy, vw, vh = virtual_screen()
    if not (vx <= x < vx + vw and vy <= y < vy + vh):
        raise ValueError(f"({x}, {y}) is outside the virtual desktop [{vx}, {vy}, {vx + vw}, {vy + vh}]")


def _dry_run_enabled() -> bool:
    return os.environ.get("WINCONTROL_DRY_RUN", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _dry_run_result(action: str, **detail) -> str:
    """Audit and return a no-side-effect result for a mutating action."""
    _audit(action, {**detail, "dry_run": True})
    return json.dumps(
        {"dry_run": True, "action": action, **detail},
        ensure_ascii=False,
    )


def _window_absent(msg: str) -> ValueError:
    """A ValueError tagged as "the window is not there" (a decidable negative).

    ``_probe_window`` reads the tag to tell "absent" from "the lookup failed";
    the exception type stays ValueError so callers and messages are unchanged.
    """
    err = ValueError(msg)
    err.absent = True
    return err


def _resolve_window(hwnd: int | None, title: str, explain: bool = True) -> tuple[int, str]:
    """Resolve hwnd/title (exactly one) to a live window and its current title.

    ``explain`` adds the closest-match hint to the "not found" error. Polling
    callers pass False: scoring every visible window on every poll is wasted
    work, and the hint is only useful on the probe that gives up.
    """
    needle = (title or "").strip()
    if hwnd is not None and needle:
        raise ValueError("pass either hwnd or title, not both")
    if hwnd is None and not needle:
        raise ValueError("pass hwnd or title")
    if hwnd is not None:
        if not user32.IsWindow(hwnd):
            raise _window_absent(f"hwnd {hwnd} is not a valid window")
        return int(hwnd), window_title(hwnd)
    found = find_window(needle)
    if found is None:
        hint = ""
        if explain:
            cands = window_candidates(needle)
            if cands:
                hint = "; closest: " + ", ".join(
                    f"{c['title']!r} (hwnd={c['hwnd']}, pid={c['pid']}, {c['state']})"
                    for c in cands
                )
        raise _window_absent(f"no visible window matching {needle!r}{hint}; use window_list()")
    return found, window_title(found)


def _foreground_info() -> tuple[int, str]:
    wid = int(foreground_window())
    return wid, (window_title(wid) if wid else "")


def _foreground_snapshot() -> dict:
    """Window identity of the current foreground, for expect/dexter evidence."""
    wid, title = _foreground_info()
    return {
        "hwnd": wid,
        "title": title,
        "class": window_class(wid) if wid else "",
        "pid": window_pid(wid) if wid else 0,
    }


# ------------------------------------------------------------- evidence bundle

# One failed assertion writes a PNG plus a UIA JSON; cap the directory so a
# long unattended run cannot fill the disk. Oldest evidence SETS go first,
# never a lone file from a pair. A malformed override must not stop the server
# from starting, so fall back to the default instead of raising at import.
def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(minimum, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


EVIDENCE_KEEP = _env_int("WINCONTROL_EVIDENCE_KEEP", 200, 10)


def _evidence_stamp(kind: str) -> str:
    """Shared base path for one evidence set (single timestamp, no suffix)."""
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    return os.path.join(EVIDENCE_DIR, f"{stamp}_{kind}")


def _evidence_base(path: str) -> str:
    """Strip the suffix so a set's PNG and JSON group together.

    Only the JSON loses a trailing ``_uia``: doing it on both would also strip
    a kind that happens to be named ``uia`` (``<stamp>_uia.png``).
    """
    base, ext = os.path.splitext(path)
    if ext.lower() == ".json" and base.endswith("_uia"):
        base = base[: -len("_uia")]
    return base


def _prune_evidence(keep: int | None = None) -> None:
    """Keep the newest ``keep`` evidence SETS; delete older sets as a unit."""
    keep = EVIDENCE_KEEP if keep is None else keep
    try:
        groups: dict[str, list[os.DirEntry]] = {}
        for entry in os.scandir(EVIDENCE_DIR):
            if entry.is_file():
                groups.setdefault(_evidence_base(entry.path), []).append(entry)
        if len(groups) <= keep:
            return
        def newest(name: str) -> tuple[float, str]:
            mtimes = []
            for entry in groups[name]:
                try:
                    mtimes.append(entry.stat().st_mtime)
                except OSError:
                    pass
            return (max(mtimes) if mtimes else 0.0, name)

        # Name is the timestamp, so it breaks ties when mtime granularity is
        # too coarse (FAT/exFAT and some network shares) to order two sets.
        ordered = sorted(groups, key=newest, reverse=True)
        for name in ordered[keep:]:
            for entry in groups[name]:
                try:
                    os.remove(entry.path)
                except OSError:
                    pass
    except OSError:
        pass


def _save_png(img, base: str) -> str:
    path = base + ".png"
    img.save(path)
    _prune_evidence()
    return path


def _save_json(payload: dict, base: str) -> str:
    path = base + ".json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    _prune_evidence()
    return path


def _evidence_image(wid: int | None = None, bbox=None):
    """Screenshot for a failed assertion; window capture first, screen fallback."""
    if wid is not None:
        img = _print_window(wid)
        if img is not None:
            return img
        left, top, right, bottom = extended_frame_rect(wid)
        vx, vy, vw, vh = virtual_screen()
        bbox = (max(vx, left), max(vy, top), min(vx + vw, right), min(vy + vh, bottom))
    return ImageGrab.grab(bbox=bbox, all_screens=True) if bbox else ImageGrab.grab(all_screens=True)


def _collect_evidence(
    kind: str,
    wid: int | None = None,
    bbox=None,
    image=None,
) -> dict:
    """Best-effort screenshot + UIA snapshot for a failed expect.

    Never raises: a failure to capture must not hide the assertion result.
    Both files share one timestamp so they belong to the same failure.
    """
    base = _evidence_stamp(kind)
    evidence: dict = {}
    try:
        img = image if image is not None else _evidence_image(wid=wid, bbox=bbox)
        if img is not None:
            evidence["screenshot"] = _save_png(img, base)
    except Exception as exc:
        evidence["screenshot_error"] = f"{type(exc).__name__}: {exc}"
    if wid is not None:
        try:
            tree = uia_mod.tree(wid, depth=3, text_only=True, max_nodes=400)
            evidence["uia"] = _save_json(tree, base + "_uia")
        except Exception as exc:
            evidence["uia_error"] = f"{type(exc).__name__}: {exc}"
    try:
        evidence["foreground"] = _foreground_snapshot()
    except Exception as exc:
        evidence["foreground_error"] = f"{type(exc).__name__}: {exc}"
    return evidence


def _ensure_injectable(wid: int | None, context: str = "target window") -> None:
    """Fail before focus/input when UIPI would silently block this window.

    Windows blocks a lower-integrity process from injecting into a higher one.
    The target is left untouched (no restore, no focus) so the caller gets a
    deterministic error instead of keys landing somewhere else.
    """
    if not wid:
        return
    pid = window_pid(wid)
    target = process_integrity(pid)
    current = current_integrity()
    if not target or not current:
        return
    if int(target["rid"]) > int(current["rid"]):
        raise ToolError(
            f"{context} (hwnd={wid}, pid={pid}) has {target['name']} integrity "
            f"(0x{target['rid']:x}), higher than this server's {current['name']} "
            f"integrity (0x{current['rid']:x}); Windows UIPI blocks input. "
            "Restart the server elevated with system_info(action=\"relaunch_elevated\") "
            "or run wincontrol from an elevated terminal."
        )


def _input_target(hwnd: int | None, title: str, focus: bool, dry_run: bool = False) -> dict:
    """Resolve an optional input target and report where the keys will land.

    With focus=True a named target must actually reach the foreground;
    otherwise the call fails instead of typing into whatever happens to be
    in front. An unnamed target keeps the old "type into current focus"
    behaviour. dry_run skips window state changes and foreground requests.
    """
    target = None
    target_title = ""
    if hwnd is not None or (title or "").strip():
        target, target_title = _resolve_window(hwnd, title)
        _ensure_injectable(target)
        if focus and not dry_run:
            if is_minimized(target):
                show_window(target, restore=True)
                time.sleep(0.25)
            if not focus_only(target):
                time.sleep(0.15)
                if not focus_only(target):
                    raise ToolError(
                        f"could not focus {target_title!r} (hwnd={target}); refusing to send "
                        "input to whichever window happens to be in front - click it once, "
                        "or pass focus=False to target the current foreground deliberately"
                    )
            time.sleep(0.1)
    fg, fg_title = _foreground_info()
    if target is None:
        _ensure_injectable(fg, context="foreground window")
    ctx = {
        "target_hwnd": target,
        "target_title": target_title or None,
        "foreground_hwnd": fg,
        "foreground_title": fg_title,
    }
    if target is not None and fg != target:
        ctx["warning"] = (
            f"target hwnd {target} is not foreground (foreground is {fg} {fg_title!r}); "
            "input went to the foreground window"
        )
    return ctx


def _input_context(hwnd: int | None, title: str, focus: bool, dry: bool) -> dict:
    """Call _input_target without the new keyword on the normal path.

    Keeping the no-dry call signature unchanged avoids breaking callers/tests
    that wrap or monkeypatch _input_target.
    """
    if dry:
        return _input_target(hwnd, title, focus, dry_run=True)
    return _input_target(hwnd, title, focus)


def _input_result(ctx: dict, extra: dict) -> str:
    """Finish the before/after foreground snapshot and serialise the reply."""
    after_hwnd, after_title = _foreground_info()
    result = {
        **ctx,
        **extra,
        "foreground_after_hwnd": after_hwnd,
        "foreground_after_title": after_title,
    }
    if extra.get("dry_run"):
        # Nothing was injected, so "input went to the foreground window" and
        # "foreground changed during injection" would both be false alarms.
        result.pop("warning", None)
        return json.dumps(result, ensure_ascii=False)
    if after_hwnd != ctx["foreground_hwnd"]:
        changed = (
            f"foreground changed during injection: hwnd {ctx['foreground_hwnd']} -> "
            f"{after_hwnd} {after_title!r}"
        )
        result["warning"] = f"{ctx['warning']}; {changed}" if ctx.get("warning") else changed
    return json.dumps(result, ensure_ascii=False)


def _match_window_row(title: str, hwnd: int | None, state: str) -> dict | None:
    """Current row for a wait_* probe; None means "not there yet"."""
    if hwnd is not None:
        if not user32.IsWindow(hwnd):
            return None
        row = {"hwnd": int(hwnd), "title": window_title(hwnd), "state": window_state(hwnd)}
    else:
        needle = (title or "").strip().lower()
        if not needle:
            return None
        rows = [r for r in list_windows() if needle in r["title"].lower()]
        if not rows:
            return None
        rows.sort(
            key=lambda r: (r["title"].strip().lower() == needle, -int(r.get("z", 0))),
            reverse=True,
        )
        row = rows[0]
    if state == "visible" and row["state"] == "minimized":
        return None
    if state not in ("visible", "exists") and row["state"] != state:
        return None
    return row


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
        "Control this Windows machine. dexter_act is the DEFAULT click path: for "
        "anything you identify visually, pass a short instruction and let the local "
        "model locate it; never estimate pixel coordinates from a screenshot. Use "
        "mouse only when you already have exact coordinates, and ui(action='click') "
        "when an accessible name is available. When the user is actively using the "
        "machine and the target window must stay in the background, drive it with "
        "ui(action='invoke'/'select'/'expand'/'collapse'/'set_value'): UIA patterns "
        "need no focus, while clicks and dexter_act do. screenshot inspects "
        "before/after; expect(kind='window'|'element'|'region'|'process') is the "
        "read-only assertion for 'did the action actually take effect', and returns "
        "a screenshot/UIA evidence bundle on failure. window, keys, type_text, "
        "clipboard, wait and background cover targeted actions; window(action='tabs') "
        "lists Chromium tabs. Coordinates are virtual-desktop physical pixels. "
        "Elevated windows reject input unless this server is elevated; system_info "
        "reports that. Mutating actions go to actions.log."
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
    hwnd: int | None = None,
    source: str = "screen",
    fingerprint: bool = False,
) -> list[TextContent | ImageContent]:
    """Capture the screen or a window.

    source="screen" (default): virtual desktop, explicit x/y/width/height, or
    a window's screen rectangle. source="window": occlusion-safe PrintWindow
    capture of `window`/`hwnd` without focusing it. max_side downscales the
    longest edge; fmt="jpeg" + quality shrinks payload. fingerprint adds a
    sha256 of the returned RGB pixels (screen source only).
    """
    source = (source or "screen").strip().lower()
    if source not in ("screen", "window"):
        raise ValueError("source must be 'screen' or 'window'")
    if source == "window":
        if not window and hwnd is None:
            raise ValueError("source='window' requires window= or hwnd=")
        if any(v is not None for v in (x, y, width, height)):
            raise ValueError("source='window' does not accept x/y/width/height")
        if fingerprint:
            raise ValueError("fingerprint is only supported for source='screen'")
        return window_image(
            title=window, hwnd=hwnd, max_side=max_side, fmt=fmt, quality=quality
        )
    vx, vy, vw, vh = virtual_screen()
    area = (x, y, width, height)
    if not window and hwnd is None and any(v is not None for v in area) and not all(
        v is not None for v in area
    ):
        raise ValueError("x/y/width/height must be given together")
    if window or hwnd is not None:
        wid, wtitle = _resolve_window(hwnd, window)
        left, top, right, bottom = extended_frame_rect(wid)
        bbox = (max(vx, left), max(vy, top), min(vx + vw, right), min(vy + vh, bottom))
    elif all(v is not None for v in area):
        x0 = max(vx, min(int(x), vx + vw))
        y0 = max(vy, min(int(y), vy + vh))
        x1 = max(x0, min(int(x) + int(width), vx + vw))
        y1 = max(y0, min(int(y) + int(height), vy + vh))
        bbox = (x0, y0, x1, y1)
    else:
        bbox = (vx, vy, vx + vw, vy + vh)

    if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        if window or hwnd is not None:
            raise ValueError(f"window {wtitle!r} is off-screen or minimized; restore it first")
        raise ValueError(f"empty capture region {bbox}")

    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    src_w, src_h = img.size
    payload, mime = _encode_image(img, max_side, fmt, quality)
    out_w, out_h = img.size
    size_note = f"{src_w}x{src_h}"
    if (out_w, out_h) != (src_w, src_h):
        size_note += f" (downscaled to {out_w}x{out_h})"
    cx, cy = input_cursor_pos()
    info = (
        f"captured {size_note} px, region=[{bbox[0]}, {bbox[1]}, {bbox[2]}, {bbox[3]}], "
        f"cursor=({cx}, {cy}); click/move coordinates use this same physical-pixel space"
    )
    if fingerprint:
        info += f", sha256={vision_mod.fingerprint(img)}"
    return [
        TextContent(type="text", text=info),
        ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=mime),
    ]


@safe
def window_image(
    title: str,
    max_side: int = 0,
    fmt: str = "png",
    quality: int = 90,
    hwnd: int | None = None,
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
    wid, wtitle = _resolve_window(hwnd, title)
    img = _print_window(wid)
    source = "printwindow (background, occluded-safe)"
    if img is None:
        if is_minimized(wid):
            raise ValueError(f"window {wtitle!r} is minimized; restore it first (focus_window)")
        left, top, right, bottom = extended_frame_rect(wid)
        vx, vy, vw, vh = virtual_screen()
        bbox = (max(vx, left), max(vy, top), min(vx + vw, right), min(vy + vh, bottom))
        if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            raise ValueError(f"window {wtitle!r} is off-screen and PrintWindow rendered nothing")
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
        source = "screen-grab fallback (window must be visible)"
    src_w, src_h = img.size
    payload, mime = _encode_image(img, max_side, fmt, quality)
    out_w, out_h = img.size
    size_note = f"{src_w}x{src_h}"
    if (out_w, out_h) != (src_w, src_h):
        size_note += f" (downscaled to {out_w}x{out_h})"
    info = f"window {wtitle!r}: {size_note} px via {source}; window not focused"
    return [
        TextContent(type="text", text=info),
        ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=mime),
    ]


@server.tool()
@safe
def image_diff(a: str, b: str, threshold: int = 16) -> str:
    """Compare two images pixel-by-pixel and report what changed.

    `a` and `b` accept an absolute file path, a `data:image/...;base64,...`
    URL, or a raw base64 image (for example the payload returned by
    screenshot). Images must have the same dimensions; otherwise a readable
    error asks you to recapture with the same region/max_side. A pixel counts
    as changed when its largest RGB channel delta exceeds `threshold`
    (0-254, default 16). Returns changed_ratio, changed_pixels, union `bbox`
    in image pixels, size, threshold and mean_abs_diff. Use it to check
    "did clicking actually change the screen"; it does not replace looking
    at the image or the model's judgment.
    """
    result = vision_mod.diff(a, b, threshold=threshold)
    _audit(
        "image_diff",
        {"a": a[:120], "b": b[:120], "threshold": threshold,
         "changed_ratio": result["changed_ratio"]},
    )
    return json.dumps(result, ensure_ascii=False)


@safe
def bg_click(
    title: str,
    x: int,
    y: int,
    button: str = "left",
    double: bool = False,
    menu: bool = False,
    hwnd: int | None = None,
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
    wid, wtitle = _resolve_window(hwnd, title)
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    _ensure_injectable(wid)
    if _dry_run_enabled():
        return _dry_run_result(
            "bg_click", title=wtitle, hwnd=wid, screen=[x, y],
            button=button, double=double, menu=menu,
        )
    posted = background_mod.click(wid, x, y, button=button, double=double, menu=menu)
    _audit("bg_click", {"title": wtitle, "hwnd": wid, "screen": [x, y],
                        "client": posted["client"], "button": button,
                        "double": double, "menu": menu})
    return (
        f"posted {button}{' double' if double else ''} click ({posted['target']}) to {wtitle!r} "
        f"at ({x}, {y}); physical cursor untouched, window not focused"
    )


@safe
def bg_menu(title: str, path: str, hwnd: int | None = None) -> str:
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
    wid, wtitle = _resolve_window(hwnd, title)
    if not path.strip():
        raise ValueError("path is empty")
    _ensure_injectable(wid)
    if _dry_run_enabled():
        return _dry_run_result("bg_menu", title=wtitle, hwnd=wid, path=path)
    matched = background_mod.menu_command(wid, path)
    _audit("bg_menu", {"title": wtitle, "hwnd": wid, "path": path,
                       "matched": matched["matched"], "item_id": matched["item_id"]})
    return (
        f"posted WM_COMMAND id={matched['item_id']} for menu path "
        f"{' -> '.join(matched['matched'])} on {wtitle!r}; no popup, no mouse, window not focused"
    )


@safe
def bg_scroll(title: str, amount: int, x: int | None = None, y: int | None = None,
              hwnd: int | None = None) -> str:
    """Post wheel events into a window's message queue (background scrolling).

    Same reach as bg_click: conventional Win32 windows yes, GPU-composited /
    Chromium apps often no. amount in wheel ticks (positive up, negative down).
    x, y are physical desktop coordinates; default to the window's center.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    _ensure_injectable(wid)
    if _dry_run_enabled():
        return _dry_run_result("bg_scroll", title=wtitle, hwnd=wid,
                               screen=[x, y] if x is not None and y is not None else None,
                               amount=amount)
    posted = background_mod.scroll(wid, amount, x, y)
    sx, sy = posted["screen"]
    cx, cy = posted["client"]
    _audit("bg_scroll", {"title": wtitle, "hwnd": wid, "screen": [sx, sy], "amount": amount})
    return f"posted {amount} wheel ticks to {wtitle!r} at client ({cx}, {cy}); cursor untouched"


@safe
def bg_key(title: str, tokens: list[str], hwnd: int | None = None) -> str:
    """Post keyboard messages into a window's focused control (background).

    Unlike keys(), nothing is injected through SendInput: WM_CHAR (text) and
    WM_KEYDOWN/WM_KEYUP (key names) go to the control that owns keyboard focus
    in the target's UI thread and belongs to the same top-level window
    (Explorer's inline rename, a dialog's edit box), so the window is never
    activated. Same reach as the rest of background(): conventional Win32
    controls yes, UWP/XAML and Chromium/Electron often ignore posted input.

    tokens: "text:..." for literal text, one printable char, or a key name
    (enter/tab/esc/up/.../f1-f24). Modifier combos are rejected - posted
    messages carry no keyboard state.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    _ensure_injectable(wid)
    # Validate and classify before any side effect, so a combo is rejected the
    # same way (and the same message content) in dry run and for real.
    planned = background_mod.plan(tokens)
    masked = _text_payload(planned["text"]) if planned["text"] else {}
    if _dry_run_enabled():
        return _dry_run_result(
            "bg_key", title=wtitle, hwnd=wid, keys=planned["keys"],
            tokens=len(tokens), **masked,
        )
    result = background_mod.key(wid, tokens)
    _audit(
        "bg_key",
        {
            "title": wtitle,
            "hwnd": wid,
            "target": result["target"],
            "posted_to": result["hwnd"],
            "keys": result["keys"],
            "chars": result["chars"],
            "failed": result["failed"],
            **masked,
        },
    )
    if result["keydowns"] or result["keyups"]:
        sent = " + ".join(result["keys"])
    elif result["chars"]:
        sent = f"{result['chars']} chars"
    else:
        sent = "nothing"
    text = (
        f"posted {sent} to {result['target']} {result['hwnd']} of {wtitle!r}; "
        "no foreground, no cursor, no SendInput"
    )
    if result.get("warning"):
        text += f"; warning: {result['warning']}"
    if result["failed"]:
        text += f"; {result['failed']} messages were refused by the target"
    return text


@safe
def mouse_down(button: str = "left", x: int | None = None, y: int | None = None) -> str:
    """Press and hold a mouse button without releasing it (for selections/drags).

    Pair with move()/mouse_up() to select text or drag. button is left, right
    or middle. Optional x/y moves the cursor first; both or neither required.
    """
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    if (x is None) != (y is None):
        raise ValueError("x and y must be given together")
    if x is not None:
        _check_bounds(x, y)
    if _dry_run_enabled():
        return _dry_run_result("mouse_down", button=button,
                               cursor=[x, y] if x is not None else None)
    if x is not None:
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
    down, _up = _BUTTON_FLAGS[button]
    _mouse_event(down)
    time.sleep(0.03)  # let the target register the press before a drag
    cx, cy = input_cursor_pos()
    _audit("mouse_down", {"button": button, "cursor": [cx, cy]})
    return f"mouse {button} down at ({cx}, {cy}); call mouse_up({button!r}) to release"


@safe
def mouse_up(button: str = "left", x: int | None = None, y: int | None = None) -> str:
    """Release a mouse button held by mouse_down()."""
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    if (x is None) != (y is None):
        raise ValueError("x and y must be given together")
    if x is not None:
        _check_bounds(x, y)
    if _dry_run_enabled():
        return _dry_run_result("mouse_up", button=button,
                               cursor=[x, y] if x is not None else None)
    if x is not None:
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
    _down, up = _BUTTON_FLAGS[button]
    time.sleep(0.05)  # let queued moves update the selection before releasing
    _mouse_event(up)
    cx, cy = input_cursor_pos()
    _audit("mouse_up", {"button": button, "cursor": [cx, cy]})
    return f"mouse {button} up at ({cx}, {cy})"


@safe
def click(
    x: int,
    y: int,
    button: str = "left",
    double: bool = False,
    modifiers: list[str] | None = None,
    count: int = 1,
    interval: float = 0.1,
) -> str:
    """Click at an exact pixel you already know (escape hatch, use sparingly).

    NEVER estimate x/y by eyeballing a screenshot - that is what
    dexter_act() is for. Legitimate uses: re-clicking a point returned by an
    earlier tool result (dexter_act capture, an app's own coordinates), or a
    target whose pixel position is known exactly from the app/API.

    button: 'left' (default), 'right' or 'middle'. double=True is shorthand
    for count=2. modifiers is a list of ctrl/alt/shift/win to hold around the
    click(s), e.g. modifiers=["ctrl"] opens a link in a new browser tab.
    count clicks are separated by interval seconds (default 0.1); use
    interval=0.2 for a deliberate double-click.
    """
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    count = max(1, min(int(count), 10))
    if double and count == 1:
        count = 2
    interval = max(0.01, min(float(interval), 1.0))
    mods: list[int] = []
    if isinstance(modifiers, str):
        modifiers = [modifiers]
    for token in modifiers or []:
        vk = _resolve_key(token)
        if vk not in (0x11, 0x12, 0x10, 0x5B):
            raise ValueError(f"modifier must be ctrl/alt/shift/win, got {token!r}")
        mods.append(vk)
    _check_bounds(x, y)
    if _dry_run_enabled():
        return _dry_run_result(
            "click", x=int(x), y=int(y), button=button, double=double,
            count=count, modifiers=[m for m in (modifiers or [])], interval=interval,
        )
    down, up = _BUTTON_FLAGS[button]
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    try:
        for vk in mods:
            _send([_key(vk)])
        for i in range(count):
            _mouse_event(down)
            time.sleep(0.06)
            _mouse_event(up)
            if i < count - 1:
                time.sleep(interval)
    finally:
        for vk in reversed(mods):
            _send([_key(vk, up=True)])
    _audit(
        "click",
        {"x": x, "y": y, "button": button, "double": double, "count": count,
         "modifiers": [m for m in (modifiers or [])], "interval": interval},
    )
    suffix = f" x{count}" if count > 1 else ""
    mod_note = f"+{'+'.join(modifiers)}" if modifiers else ""
    return f"clicked ({x}, {y}) {button}{mod_note}{suffix} (interval={interval}s)"


@safe
def move(x: int, y: int) -> str:
    """Move the cursor to (x, y) without clicking."""
    _check_bounds(x, y)
    if _dry_run_enabled():
        return _dry_run_result("move", x=int(x), y=int(y))
    user32.SetCursorPos(int(x), int(y))
    return f"moved to ({x}, {y})"


@safe
def scroll(x: int, y: int, amount: int) -> str:
    """Scroll the mouse wheel at (x, y); cursor moves there first.

    amount is in wheel ticks: positive scrolls up, negative scrolls down
    (e.g. -3 scrolls three ticks down).
    """
    _check_bounds(x, y)
    if _dry_run_enabled():
        return _dry_run_result("scroll", x=int(x), y=int(y), amount=amount)
    wheel_at(x, y, amount)
    _audit("scroll", {"x": x, "y": y, "amount": amount})
    return f"scrolled {amount} ticks at ({x}, {y})"


@safe
def drag(x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> str:
    """Press and hold the left button at (x1, y1), drag to (x2, y2), release."""
    _check_bounds(x1, y1)
    _check_bounds(x2, y2)
    steps = max(2, min(int(steps), 100))
    if _dry_run_enabled():
        return _dry_run_result("drag", **{"from": [x1, y1], "to": [x2, y2], "steps": steps})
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
def type_text(
    text: str,
    window: str = "",
    hwnd: int | None = None,
    focus: bool = True,
    enter: bool = False,
) -> str:
    """Type text into the currently focused control using Unicode key events.

    Works with Chinese and other scripts. Pass `window` (title substring) or
    `hwnd` to verify/force the destination first; focus=True fails instead of
    typing into a different window when SetForegroundWindow is refused.
    enter=True presses Enter once after the text (handy for search boxes).
    Returns the foreground hwnd/title seen before and after injection.
    """
    if not text:
        raise ValueError("text is empty")
    dry = _dry_run_enabled()
    ctx = _input_context(hwnd, window, focus, dry)
    if dry:
        _audit(
            "type_text",
            {**_text_payload(text), "target_hwnd": ctx["target_hwnd"],
             "foreground_hwnd": ctx["foreground_hwnd"], "enter": enter, "dry_run": True},
        )
        return _input_result(
            ctx, {"ok": True, "dry_run": True, "chars": len(text), "enter": enter,
                  "focus_requested": focus}
        )
    input_type_text(text, 0.015)
    if enter:
        input_press_enter()
    _audit(
        "type_text",
        {**_text_payload(text), "target_hwnd": ctx["target_hwnd"],
         "foreground_hwnd": ctx["foreground_hwnd"], "enter": enter},
    )
    return _input_result(
        ctx, {"ok": True, "chars": len(text), "enter": enter, "focus_requested": focus}
    )


@safe
def press_key(
    keys: str,
    window: str = "",
    hwnd: int | None = None,
    focus: bool = True,
) -> str:
    """Press a key or key combination.

    Examples: 'enter', 'esc', 'tab', 'space', 'delete', 'f5', 'up',
    'ctrl+c', 'alt+tab', 'win+r', 'ctrl+shift+esc'. Modifiers (ctrl, alt,
    shift, win) are held while the final key is pressed, then released.

    Pass `window`/`hwnd` to send the combo to a specific window; focus=True
    brings it forward first and fails if that is refused. The reply reports
    the foreground hwnd/title before and after, so a key that landed in the
    wrong window is visible instead of silent.
    """
    inputs = _combo_inputs(keys)
    dry = _dry_run_enabled()
    ctx = _input_context(hwnd, window, focus, dry)
    if dry:
        _audit(
            "press_key",
            {"keys": keys, "target_hwnd": ctx["target_hwnd"],
             "foreground_hwnd": ctx["foreground_hwnd"], "dry_run": True},
        )
        return _input_result(
            ctx, {"ok": True, "dry_run": True, "keys": keys, "focus_requested": focus}
        )
    _send(inputs)
    _audit(
        "press_key",
        {"keys": keys, "target_hwnd": ctx["target_hwnd"],
         "foreground_hwnd": ctx["foreground_hwnd"]},
    )
    return _input_result(ctx, {"ok": True, "keys": keys, "focus_requested": focus})


@safe
def send_keys(
    keys: list[str],
    interval: float = 0.05,
    window: str = "",
    hwnd: int | None = None,
    focus: bool = True,
) -> str:
    """Run a mixed sequence of key combos and text in one focused call.

    Each step is one of:
    - a key or combo: `enter`, `tab`, `f6`, `ctrl+a`, `alt+tab`, `shift+home`
    - a text run: `hello`, `https://example.com` (anything that is not a key)
    - `text:` prefix to force text, including plus signs: `text:a+b`

    Steps run in order with `interval` seconds between them. On the first
    failure it stops immediately and returns `{ok:false, step, key, error,
    executed}` instead of raising, so the caller can see how far it got.
    Target/foreground hwnd and title are included like press_key.
    """
    if not keys:
        raise ValueError("keys must not be empty")
    if len(keys) > 200:
        raise ValueError("keys accepts at most 200 steps")
    interval = max(0.0, min(float(interval), 1.0))
    dry = _dry_run_enabled()
    if dry:
        ctx = _input_context(hwnd, window, focus, True)

        def _dry_failure(step: int, token: str, exc: Exception) -> str:
            _audit(
                "send_keys",
                {"steps": len(keys), "failed_step": step, "key": token,
                 "target_hwnd": ctx["target_hwnd"], "executed": step - 1,
                 "dry_run": True},
            )
            return _input_result(
                ctx,
                {"ok": False, "dry_run": True, "step": step, "key": token,
                 "error": f"{type(exc).__name__}: {exc}", "executed": step - 1},
            )

        for step, raw in enumerate(keys, 1):
            token = str(raw)
            try:
                if not token.strip():
                    raise ValueError("empty step")
                if token.startswith("text:"):
                    if not token[5:]:
                        raise ValueError("text is empty")
                elif "+" in token or _is_key_token(token):
                    _combo_inputs(token)
            except Exception as exc:
                return _dry_failure(step, token, exc)
        _audit(
            "send_keys",
            {"steps": len(keys), "interval": interval, "target_hwnd": ctx["target_hwnd"],
             "focus_requested": focus, "dry_run": True},
        )
        return _input_result(
            ctx,
            {"ok": True, "dry_run": True, "steps": len(keys), "interval": interval,
             "focus_requested": focus},
        )
    ctx = _input_target(hwnd, window, focus)
    executed = 0
    for step, raw in enumerate(keys, 1):
        token = str(raw)
        try:
            if not token.strip():
                raise ValueError("empty step")
            if token.startswith("text:"):
                input_type_text(token[5:], 0.015)
            elif "+" in token or _is_key_token(token):
                _send(_combo_inputs(token))
            else:
                input_type_text(token, 0.015)
            executed = step
        except Exception as exc:
            _audit(
                "send_keys",
                {"steps": len(keys), "failed_step": step, "key": token,
                 "target_hwnd": ctx["target_hwnd"], "executed": executed},
            )
            return _input_result(
                ctx,
                {"ok": False, "step": step, "key": token,
                 "error": f"{type(exc).__name__}: {exc}", "executed": executed},
            )
        if step < len(keys):
            time.sleep(interval)
    _audit(
        "send_keys",
        {"steps": len(keys), "interval": interval, "target_hwnd": ctx["target_hwnd"],
         "focus_requested": focus},
    )
    return _input_result(
        ctx,
        {"ok": True, "steps": len(keys), "interval": interval, "focus_requested": focus},
    )


@safe
def hold(key: str, window: str = "", hwnd: int | None = None, focus: bool = True) -> str:
    """Press and keep a key down until release() (e.g. hold("shift")).

    A combo such as `ctrl+shift` holds every key in order. Calling hold twice
    for an already-held key raises instead of stacking another keydown; call
    release(key) when done. The server never auto-releases held keys, so a
    crashed client can leave a modifier down - release it explicitly.
    """
    parts = [p for p in key.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"empty key combo: {key!r}")
    vks = [_resolve_key(p) for p in parts]
    already = [p for p, vk in zip(parts, vks) if vk in _HELD_KEYS]
    if already:
        raise ValueError(f"already held: {', '.join(already)}; call release first")
    dry = _dry_run_enabled()
    ctx = _input_context(hwnd, window, focus, dry)
    if dry:
        _audit(
            "hold",
            {"key": key, "target_hwnd": ctx["target_hwnd"],
             "held_keys": sorted(_HELD_KEYS.values()), "dry_run": True},
        )
        return _input_result(
            ctx,
            {"ok": True, "dry_run": True, "held": key,
             "held_keys": sorted(_HELD_KEYS.values()), "focus_requested": focus},
        )
    _send([_key(vk) for vk in vks])
    for part, vk in zip(parts, vks):
        _HELD_KEYS[vk] = part.strip().lower()
    _audit(
        "hold",
        {"key": key, "target_hwnd": ctx["target_hwnd"], "held_keys": sorted(_HELD_KEYS.values())},
    )
    return _input_result(
        ctx,
        {"ok": True, "held": key, "held_keys": sorted(_HELD_KEYS.values()),
         "focus_requested": focus},
    )


@safe
def release(key: str, window: str = "", hwnd: int | None = None, focus: bool = True) -> str:
    """Release a key held by hold(); safe to call for a key that is not held."""
    parts = [p for p in key.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"empty key combo: {key!r}")
    vks = [_resolve_key(p) for p in parts]
    dry = _dry_run_enabled()
    ctx = _input_context(hwnd, window, focus, dry)
    if dry:
        was_held = all(vk in _HELD_KEYS for vk in vks)
        _audit(
            "release",
            {"key": key, "target_hwnd": ctx["target_hwnd"], "was_held": was_held,
             "held_keys": sorted(_HELD_KEYS.values()), "dry_run": True},
        )
        return _input_result(
            ctx,
            {"ok": True, "dry_run": True, "released": key, "was_held": was_held,
             "held_keys": sorted(_HELD_KEYS.values()), "focus_requested": focus},
        )
    _send([_key(vk, up=True) for vk in reversed(vks)])
    was_held = all(vk in _HELD_KEYS for vk in vks)
    for vk in vks:
        _HELD_KEYS.pop(vk, None)
    _audit(
        "release",
        {"key": key, "target_hwnd": ctx["target_hwnd"], "was_held": was_held,
         "held_keys": sorted(_HELD_KEYS.values())},
    )
    result = {"ok": True, "released": key, "was_held": was_held,
              "held_keys": sorted(_HELD_KEYS.values()), "focus_requested": focus}
    if not was_held:
        result["warning"] = f"{key!r} was not held by this server; sent key-up anyway"
    return _input_result(ctx, result)


@safe
def repeat(
    key: str,
    n: int = 5,
    interval: float = 0.05,
    window: str = "",
    hwnd: int | None = None,
    focus: bool = True,
) -> str:
    """Press the same key or combo n times with a delay between presses."""
    n = max(1, min(int(n), 200))
    interval = max(0.0, min(float(interval), 1.0))
    inputs = _combo_inputs(key)
    dry = _dry_run_enabled()
    ctx = _input_context(hwnd, window, focus, dry)
    if dry:
        _audit(
            "repeat",
            {"key": key, "n": n, "interval": interval,
             "target_hwnd": ctx["target_hwnd"], "focus_requested": focus, "dry_run": True},
        )
        return _input_result(
            ctx,
            {"ok": True, "dry_run": True, "key": key, "repeats": n,
             "interval": interval, "focus_requested": focus},
        )
    executed = 0
    for step in range(1, n + 1):
        try:
            _send(inputs)
            executed = step
        except Exception as exc:
            _audit(
                "repeat",
                {"key": key, "n": n, "failed_step": step,
                 "target_hwnd": ctx["target_hwnd"], "executed": executed},
            )
            return _input_result(
                ctx,
                {"ok": False, "step": step, "key": key,
                 "error": f"{type(exc).__name__}: {exc}", "executed": executed},
            )
        if step < n:
            time.sleep(interval)
    _audit(
        "repeat",
        {"key": key, "n": n, "interval": interval,
         "target_hwnd": ctx["target_hwnd"], "focus_requested": focus},
    )
    return _input_result(
        ctx,
        {"ok": True, "key": key, "repeats": n, "interval": interval,
         "focus_requested": focus},
    )


@safe
def clipboard_get() -> str:
    """Read the clipboard as Unicode text.

    Returns "" when the clipboard has no text. The audit log records only the
    character count, never the content.
    """
    text = clipboard_mod.get_text()
    _audit("clipboard_get", {"chars": len(text)})
    return text


@safe
def clipboard_set(text: str) -> str:
    """Replace the clipboard with `text` (CJK/emoji safe).

    Retries three times when another process holds the clipboard open, then
    raises a readable error. The reply and audit log carry the length only.
    """
    if _dry_run_enabled():
        return _dry_run_result("clipboard_set", chars=len(text))
    count = clipboard_mod.set_text(text)
    _audit("clipboard_set", {"chars": count})
    return f"copied {count} characters"


@safe
def window_list(
    pid: int | None = None,
    visible_only: bool = True,
    min_width: int = 0,
    min_height: int = 0,
    title_substr: str = "",
) -> str:
    """List top-level windows in z-order with hwnd, state and physical rect.

    Chrome builds one top-level window per tab; duplicates sharing
    (pid, rect, class) are collapsed into the front-most entry and the extra
    handles are listed under `siblings`. `rect` is physical pixels;
    `rect_logical` is the same rectangle in 96-DPI logical pixels (what
    DPI-unaware tools report). visible_only=False also returns hidden and
    minimized windows. Filters apply after dedup; `z=0` is the front-most
    window.
    """
    rows = []
    for row in list_windows(include_hidden=not visible_only):
        if visible_only and row["state"] == "minimized":
            continue
        if pid is not None and row["pid"] != pid:
            continue
        if title_substr and title_substr.lower() not in row["title"].lower():
            continue
        width = row["rect"][2] - row["rect"][0]
        height = row["rect"][3] - row["rect"][1]
        if width < min_width or height < min_height:
            continue
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False, indent=2)


@safe
def ui_tree(
    hwnd: int | None = None,
    title: str = "",
    depth: int = 3,
    text_only: bool = True,
    max_nodes: int = 400,
) -> str:
    """Dump the UI Automation tree of a window (read-only).

    Each node carries `role`, `name`, `automation_id`, physical-pixel `bbox`
    and `center`. `text_only` drops unnamed leaf nodes but keeps unnamed
    containers that lead to named children. Chromium's web content lives in a
    separate `Chrome_RenderWidgetHostHWND`; it is attached as an extra
    renderer node so page elements are visible without passing that hwnd.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    data = uia_mod.tree(wid, depth=depth, text_only=text_only, max_nodes=max_nodes)
    data["title"] = wtitle
    _audit(
        "ui_tree",
        {"hwnd": wid, "depth": data["depth"], "nodes": data["nodes"],
         "truncated": data["truncated"]},
    )
    return json.dumps(data, ensure_ascii=False)


@safe
def find_element(
    hwnd: int | None = None,
    name: str = "",
    role: str | None = None,
    title: str = "",
    timeout: float = 0.0,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
) -> str:
    """Find a UIA element by accessible name, optionally filtered by role.

    Exact names win, then prefix/substring, then fuzzy similarity. Returns
    `found`, `element` and the top-3 `candidates` with a `score`; each
    candidate also lists the `patterns` its control exposes, which tells you
    whether invoke/select/expand/set_value can drive it in the background.
    A miss is reported with candidates instead of silence. `timeout=0` still
    searches for up to ~0.6s so a missing target fails inside the 1s budget.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    data = uia_mod.find(
        wid, name, role=role, timeout=timeout, max_depth=max_depth, max_nodes=max_nodes
    )
    data["hwnd"] = wid
    data["title"] = wtitle
    _audit(
        "find_element",
        {"hwnd": wid, "name": name, "role": role, "found": data["found"],
         "scanned": data["scanned"], "truncated": data["truncated"]},
    )
    return json.dumps(data, ensure_ascii=False)


_CLICK_MODES = ("auto", "mouse", "pattern")
_PATTERN_ACTIONS = ("invoke", "expand", "collapse", "select", "set_value")


def _element_or_raise(
    wid: int,
    wtitle: str,
    name: str,
    role: str | None,
    timeout: float,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
) -> dict:
    """uia.find(), turning a miss into a ToolError that lists the closest names.

    The depth boundary comes from ``uia.find``'s own error text (``miss_hint``)
    so the click, pattern and find paths cannot drift apart.
    """
    found = uia_mod.find(wid, name, role=role, timeout=timeout, max_depth=max_depth)
    if not found["found"]:
        cands = ", ".join(
            f"{c['name']!r} ({c['role']}, score={c['score']})" for c in found["candidates"]
        )
        raise ToolError(
            f"{found.get('error') or f'no visible element matching {name!r}'} in {wtitle!r}"
            + (f"; closest: {cands}" if cands else "")
        )
    return found["element"]


def _is_foreground(wid: int, focus: bool) -> bool:
    """Is the target in front - raising it first when focus was requested."""
    if not focus:
        return int(foreground_window()) == wid
    if focus_only(wid):
        return True
    time.sleep(0.15)
    return bool(focus_only(wid))


def _pattern_click(
    wid: int,
    wtitle: str,
    name: str,
    role: str | None,
    timeout: float,
    fallback: bool,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
) -> str:
    """Activate an element through UIA patterns: no foreground, no cursor."""
    try:
        result = uia_mod.act(
            wid, name, "click", role=role, timeout=timeout, max_depth=max_depth
        )
    except Exception as exc:
        raise ToolError(
            f"could not click {name!r} in {wtitle!r}: the window stays in the background "
            f"and no UIA activation pattern worked ({exc}). Use ui(action='find') to see "
            "which patterns the control exposes, or dexter_act once the window is in front."
        ) from exc
    element = result["element"]
    _audit(
        "click_element",
        {"hwnd": wid, "name": element["name"], "role": element["role"],
         "via": result["via"], "patterns": result["patterns"]},
    )
    payload = {
        "ok": True, "hwnd": wid, "title": wtitle, "via": result["via"],
        "element": element, "patterns": result["patterns"],
    }
    if fallback:
        payload["fallback"] = "pattern"
    return json.dumps(payload, ensure_ascii=False)


@safe
def click_element(
    hwnd: int | None = None,
    name: str = "",
    role: str | None = None,
    title: str = "",
    button: str = "left",
    double: bool = False,
    timeout: float = 0.0,
    focus: bool = True,
    mode: str = "auto",
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
) -> str:
    """Find a UIA element by name and activate it.

    mode="auto" (default) clicks with the physical mouse when the window can
    be brought forward, and otherwise falls back to a UIA pattern (Invoke ->
    LegacyIAccessible -> SelectionItem) so a background window can still be
    driven while the user keeps typing. mode="mouse" always uses the physical
    mouse and fails when the window cannot be focused. mode="pattern" never
    touches the cursor or the foreground. A miss raises ToolError with the
    top-3 candidates.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    if button not in _BUTTON_FLAGS:
        raise ValueError(f"button must be one of {sorted(_BUTTON_FLAGS)}, got {button!r}")
    mode = (mode or "auto").strip().lower()
    if mode not in _CLICK_MODES:
        raise ValueError(f"mode must be one of {list(_CLICK_MODES)}, got {mode!r}")
    if mode == "pattern" and (button != "left" or double):
        raise ValueError(
            "mode='pattern' only emulates the primary action; "
            "use mode='mouse' for right/middle click or double=True"
        )
    _ensure_injectable(wid)
    if _dry_run_enabled():
        element = _element_or_raise(wid, wtitle, name, role, timeout, max_depth)
        planned = uia_mod.planned_via("click", element.get("patterns") or [])
        return _dry_run_result(
            "click_element", hwnd=wid, title=wtitle, name=element["name"],
            role=element["role"], bbox=element["bbox"], center=element["center"],
            button=button, double=double, focus_requested=focus, mode=mode,
            patterns=element.get("patterns") or [],
            planned_via="mouse" if mode == "mouse" else planned,
        )
    if mode == "pattern":
        if is_minimized(wid):
            show_window(wid, restore=True, activate=False)
            time.sleep(0.25)
        return _pattern_click(
            wid, wtitle, name, role, timeout, fallback=False, max_depth=max_depth
        )
    if is_minimized(wid):
        show_window(wid, restore=True)
        time.sleep(0.25)
    element = _element_or_raise(wid, wtitle, name, role, timeout, max_depth)
    center = element.get("center")
    foreground = _is_foreground(wid, focus)
    if mode == "mouse":
        if focus and not foreground:
            raise ToolError(
                f"could not focus {wtitle!r} (hwnd={wid}); refusing to click an element "
                "in a background window (mode='mouse'). Use mode='auto' or "
                "mode='pattern' to act through UIA patterns without the foreground."
            )
    elif not foreground:
        # A physical click would land on whatever window is on top, so the
        # background case goes through the pattern path instead.
        if button != "left" or double:
            raise ToolError(
                f"{wtitle!r} (hwnd={wid}) is in the background and UIA patterns only "
                f"emulate the primary left click, so button={button!r} "
                f"double={double} cannot be delivered. Focus the window and retry "
                "with mode='mouse', or use mode='pattern' for a plain activation."
            )
        return _pattern_click(
            wid, wtitle, name, role, timeout, fallback=True, max_depth=max_depth
        )
    if not center:
        raise ToolError(f"element {name!r} has no clickable bounding box")
    click(center[0], center[1], button=button, double=double)
    _audit(
        "click_element",
        {"hwnd": wid, "name": element["name"], "role": element["role"],
         "bbox": element["bbox"], "center": center, "via": "mouse"},
    )
    return json.dumps(
        {"ok": True, "hwnd": wid, "title": wtitle, "via": "mouse", "element": element},
        ensure_ascii=False,
    )


@safe
def pattern_element(
    hwnd: int | None = None,
    name: str = "",
    role: str | None = None,
    title: str = "",
    action: str = "invoke",
    value: str | None = None,
    timeout: float = 0.0,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
) -> str:
    """Act on one element through its UIA pattern: no focus, no mouse, no z-order change.

    This is the path for a window that has to stay in the background because
    the user is actively using the machine. Windows blocks SetForegroundWindow
    while there is recent input, but Invoke / LegacyIAccessible /
    ExpandCollapse / SelectionItem / Value calls reach the control's provider
    directly, so the window never has to come forward. Requires the control to
    expose the matching pattern; `ui(action="find")` reports them.

    A minimized window is restored without activation first, because a
    minimized window has no on-screen bbox to search.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    action = (action or "invoke").strip().lower()
    if action not in _PATTERN_ACTIONS:
        raise ValueError(f"action must be one of {list(_PATTERN_ACTIONS)}, got {action!r}")
    if action == "set_value" and value is None:
        raise ValueError('value is required for set_value; pass value="" to clear the field')
    text = "" if value is None else str(value)
    _ensure_injectable(wid)
    if _dry_run_enabled():
        element = _element_or_raise(wid, wtitle, name, role, timeout, max_depth)
        supported = element.get("patterns") or []
        planned = uia_mod.planned_via(action, supported)
        if not planned:
            raise ToolError(
                f"{element['name']!r} ({element['role']}) has no {action} pattern; "
                f"supported: {', '.join(supported) or 'none'}"
            )
        detail = {
            "hwnd": wid, "title": wtitle, "pattern_action": action,
            "name": element["name"], "role": element["role"], "via": planned,
        }
        if action == "set_value":
            detail.update(_text_payload(text))
        return _dry_run_result("ui_pattern", **detail)
    if is_minimized(wid):
        show_window(wid, restore=True, activate=False)
        time.sleep(0.25)
    result = uia_mod.act(
        wid, name, action, role=role, value=text, timeout=timeout, max_depth=max_depth
    )
    detail = {"hwnd": wid, "action": action, "name": result["element"]["name"],
              "role": result["element"]["role"], "via": result["via"],
              "noop": bool(result.get("noop")),
              "applied": result.get("applied")}
    if action == "set_value":
        detail.update(_text_payload(text))
    _audit("ui_pattern", detail)
    payload = {"ok": True, "title": wtitle, **result}
    if action == "set_value" and result.get("applied") is False:
        payload["warning"] = (
            f"SetValue() returned without error but {result['element']['name']!r} still "
            f"reads {result.get('value')!r}: the control accepts ValuePattern and ignores "
            "it. Explorer's address bar behaves this way in the background - activate the "
            "field and type into it instead (keys/type_text), or navigate via the "
            "navigation pane's SelectionItem."
        )
    return json.dumps(payload, ensure_ascii=False)


@safe
def wait_window(
    title: str = "",
    hwnd: int | None = None,
    state: str = "visible",
    timeout: float = 10.0,
    interval: float = 0.1,
) -> str:
    """Wait until a window exists in the requested state.

    `state`: visible (default, excludes minimized), exists (any state),
    normal, maximized or minimized. Polls every `interval` seconds and fails
    with the elapsed time plus the closest window titles, so a typo in
    `title` is debuggable instead of a bare timeout.
    """
    allowed = {"visible", "exists", "normal", "maximized", "minimized"}
    state = (state or "visible").strip().lower()
    if state not in allowed:
        raise ValueError(f"state must be one of {sorted(allowed)}")
    if hwnd is None and not (title or "").strip():
        raise ValueError("pass title or hwnd")
    timeout = max(0.1, min(float(timeout), 120.0))
    row, waited, timed_out = poll_until(
        lambda: _match_window_row(title, hwnd, state), timeout, interval
    )
    if timed_out or not row:
        last = "not found"
        if hwnd is not None and user32.IsWindow(hwnd):
            last = f"state={window_state(hwnd)} title={window_title(hwnd)!r}"
        cands = window_candidates(title) if title else []
        hint = "; closest: " + ", ".join(
            f"{c['title']!r} (hwnd={c['hwnd']}, {c['state']})" for c in cands
        ) if cands else ""
        raise ToolError(
            f"window {title or hwnd!r} not {state} after {waited:.1f}s; last: {last}{hint}"
        )
    _audit(
        "wait_window",
        {"title": title, "hwnd": row["hwnd"], "state": state, "waited_s": waited},
    )
    return json.dumps({"found": True, "waited_s": waited, "window": row}, ensure_ascii=False)


@safe
def wait_window_closed(
    title: str = "",
    hwnd: int | None = None,
    timeout: float = 10.0,
    interval: float = 0.1,
) -> str:
    """Wait until a window handle is destroyed (the window actually closed).

    If the target is already gone, returns immediately with ``waited_s=0``.
    Hiding or minimizing a window does not count as closed.
    """
    if hwnd is None and not (title or "").strip():
        raise ValueError("pass title or hwnd")
    target = hwnd
    if target is None:
        target = find_window(title)
    if target is None or not user32.IsWindow(target):
        _audit("wait_window_closed", {"title": title, "hwnd": target, "waited_s": 0.0})
        return json.dumps(
            {"closed": True, "hwnd": target, "waited_s": 0.0}, ensure_ascii=False
        )
    last_title = window_title(target)
    timeout = max(0.1, min(float(timeout), 120.0))
    closed, waited, timed_out = poll_until(
        lambda: not user32.IsWindow(target), timeout, interval
    )
    if timed_out or not closed:
        raise ToolError(
            f"window {last_title!r} (hwnd={target}) is still open after {waited:.1f}s; "
            f"state={window_state(target)}"
        )
    _audit("wait_window_closed", {"title": last_title, "hwnd": target, "waited_s": waited})
    return json.dumps(
        {"closed": True, "hwnd": target, "title": last_title, "waited_s": waited},
        ensure_ascii=False,
    )


@safe
def wait_title_change(
    hwnd: int | None = None,
    title: str = "",
    timeout: float = 5.0,
    interval: float = 0.1,
    foreground: bool = False,
) -> str:
    """Wait until a window's title changes (or its handle is destroyed).

    With `foreground=True` it watches whichever window is in front, which is
    what catches Chrome tab switches (each tab has its own top-level hwnd).
    """
    timeout = max(0.1, min(float(timeout), 120.0))
    if foreground:
        target = int(foreground_window())
        before = window_title(target)
        target_pid = window_pid(target)
        extra = {"foreground": True}

        def probe():
            current = int(foreground_window())
            current_title = window_title(current)
            # Ignore transient empty titles during a Chrome tab switch and
            # unrelated apps stealing the foreground: both would otherwise
            # report a useless "change".
            same_app = window_pid(current) == target_pid
            if same_app and current_title.strip() and (current != target or current_title != before):
                return {"hwnd": current, "title": current_title}
            return None
    else:
        target, before = _resolve_window(hwnd, title)
        extra = {"foreground": False}

        def probe():
            if not user32.IsWindow(target):
                return {"hwnd": target, "title": None, "closed": True}
            current_title = window_title(target)
            if current_title != before:
                return {"hwnd": target, "title": current_title}
            return None

    change, waited, timed_out = poll_until(probe, timeout, interval)
    if timed_out or not change:
        current = window_title(target) if user32.IsWindow(target) else None
        raise ToolError(
            f"title of hwnd {target} did not change from {before!r} within {waited:.1f}s; "
            f"current: {current!r}"
        )
    _audit(
        "wait_title_change",
        {"hwnd": target, "before": before, "after": change["title"], "waited_s": waited},
    )
    return json.dumps(
        {"changed": True, "hwnd": change["hwnd"], "before": before,
         "after": change["title"], "waited_s": waited, **extra},
        ensure_ascii=False,
    )


@safe
def focus_window(
    title: str, restore: bool = False, maximize: bool = False, hwnd: int | None = None
) -> str:
    """Bring the window matching `title` (substring) or `hwnd` to the foreground.
    restore/maximize adjust the window state before focusing."""
    wid, wtitle = _resolve_window(hwnd, title)
    if _dry_run_enabled():
        return _dry_run_result("focus_window", title=wtitle, hwnd=wid,
                               restore=restore, maximize=maximize)
    show_window(wid, restore=restore, maximize=maximize)
    ok = focus_only(wid)
    _audit("focus_window", {"title": wtitle, "hwnd": wid, "ok": bool(ok)})
    return (
        f"focused window {wtitle!r} (hwnd={wid}, "
        f"SetForegroundWindow={'ok' if ok else 'blocked'})"
    )


@safe
def set_window_rect(
    title: str, x: int, y: int, width: int, height: int, hwnd: int | None = None
) -> str:
    """Move/resize the window matching `title` (substring) or `hwnd` to
    (x, y, width, height).

    Coordinates are physical pixels of the virtual desktop (per-monitor DPI
    aware), so a window can be placed on any monitor. Z-order is left
    unchanged. Useful to park a target window on the primary monitor before
    dexter_act() captures it.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    if _dry_run_enabled():
        return _dry_run_result("set_window_rect", title=wtitle, hwnd=wid,
                               rect=[x, y, width, height])
    # A maximized window ignores SetWindowPos sizes, and the restore animation
    # overrides an immediate SetWindowPos: un-maximize and let it settle first.
    if is_maximized(wid):
        show_window(wid, restore=True)
        time.sleep(0.35)
    ok = window_set_rect(wid, x, y, width, height)
    time.sleep(0.2)
    left, top, right, bottom = window_rect(wid)
    _audit(
        "set_window_rect",
        {"title": wtitle, "hwnd": wid, "rect": [x, y, width, height],
         "actual": [left, top, right - left, bottom - top], "ok": bool(ok)},
    )
    return (
        f"set window {wtitle!r} to ({left}, {top}, {right - left}, {bottom - top}) "
        f"(SetWindowPos={'ok' if ok else 'failed'})"
    )


@safe
def minimize_window(title: str = "", hwnd: int | None = None) -> str:
    """Minimize a window; it stays alive and can be restored with
    set_window_state(..., "normal") or focus_window(restore=True)."""
    wid, wtitle = _resolve_window(hwnd, title)
    if _dry_run_enabled():
        return _dry_run_result("minimize_window", title=wtitle, hwnd=wid,
                               requested="minimized")
    window_set_state(wid, "minimized")
    time.sleep(0.15)
    state = window_state(wid)
    _audit("minimize_window", {"title": wtitle, "hwnd": wid, "state": state})
    return f"minimized {wtitle!r} (hwnd={wid}, state={state})"


@safe
def set_window_state(
    title: str = "", state: str = "normal", hwnd: int | None = None
) -> str:
    """Set a window to normal, minimized or maximized.

    Uses ShowWindow(SW_SHOWNORMAL/SW_MINIMIZE/SW_MAXIMIZE); the window keeps
    its process and content. `normal` also un-maximizes a previously maximized
    window instead of returning it to maximized.
    """
    state = (state or "").strip().lower()
    if state not in ("normal", "minimized", "maximized"):
        raise ValueError("state must be normal, minimized or maximized")
    wid, wtitle = _resolve_window(hwnd, title)
    if _dry_run_enabled():
        return _dry_run_result("set_window_state", title=wtitle, hwnd=wid,
                               requested=state)
    window_set_state(wid, state)
    time.sleep(0.2)
    actual = window_state(wid)
    _audit("set_window_state", {"title": wtitle, "hwnd": wid, "requested": state,
                                "actual": actual})
    return json.dumps(
        {"ok": actual == state, "hwnd": wid, "title": wtitle,
         "requested": state, "state": actual, "rect": list(window_rect(wid))},
        ensure_ascii=False,
    )


@safe
def move_to_monitor(
    title: str = "", index: int = 0, hwnd: int | None = None
) -> str:
    """Move a window to a monitor's work area, preserving (clamped) size.

    Monitor `index` is the same 0-based order reported by system_info()'s
    `monitors` (primary first). A maximized/minimized window is restored first,
    then centered in the target work area; oversized windows are shrunk to fit
    so dexter_act()'s capture box covers the whole frame.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    mons = monitors()
    index = int(index)
    if not 0 <= index < len(mons):
        raise ValueError(f"monitor index {index} out of range; available 0..{len(mons) - 1}")
    target = mons[index]
    wl, wt, wr, wb = target["work_area"]
    if _dry_run_enabled():
        return _dry_run_result("move_to_monitor", title=wtitle, hwnd=wid,
                               monitor=index, device=target["device"],
                               work_area=target["work_area"])
    if is_maximized(wid) or is_minimized(wid):
        # SW_RESTORE would return a minimized-then-maximized window to
        # maximized; force a real normal state before SetWindowPos.
        window_set_state(wid, "normal")
        time.sleep(0.35)
    left, top, right, bottom = window_rect(wid)
    width = min(max(200, right - left), wr - wl)
    height = min(max(120, bottom - top), wb - wt)
    x = wl + (wr - wl - width) // 2
    y = wt + (wb - wt - height) // 2
    ok = window_set_rect(wid, x, y, width, height)
    time.sleep(0.25)
    actual = list(window_rect(wid))
    _audit(
        "move_to_monitor",
        {"title": wtitle, "hwnd": wid, "monitor": index,
         "device": target["device"], "actual": actual, "ok": bool(ok)},
    )
    return json.dumps(
        {"ok": bool(ok), "hwnd": wid, "title": wtitle, "monitor": index,
         "device": target["device"], "work_area": target["work_area"],
         "rect": actual},
        ensure_ascii=False,
    )


_CRITICAL_PROCESSES = {
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "winlogon.exe", "dwm.exe", "explorer.exe", "sihost.exe",
    "fontdrvhost.exe", "ctfmon.exe",
}


@safe
def close_window(
    title: str = "",
    hwnd: int | None = None,
    force: bool = False,
    timeout: float = 3.0,
) -> str:
    """Ask a window to close with WM_CLOSE, optionally terminating its process.

    Refuses system/shell processes (explorer, winlogon, ...) and windows whose
    owner cannot be verified, so a typo cannot kill the desktop. `force=False`
    (default) lets the app show its save confirmation; if the window is still
    alive after `timeout`, returns ok=false and suggests force=True. `force=True`
    calls TerminateProcess on the owning process, which closes ALL of that
    process's windows - use it only on disposable apps.
    """
    wid, wtitle = _resolve_window(hwnd, title)
    if not user32.IsWindow(wid):
        raise ValueError(f"hwnd {wid} is not a valid window")
    pid = window_pid(wid)
    if pid in (0, 4) or pid == os.getpid():
        raise ValueError(f"refusing to close system/self process (pid={pid})")
    image = process_image_path(pid)
    owner = os.path.basename(image).lower() if image else ""
    if not owner:
        raise ValueError(f"cannot verify owner of hwnd {wid} (pid={pid}); refusing to close")
    if owner in _CRITICAL_PROCESSES:
        raise ValueError(f"refusing to close system process {owner!r} (pid={pid})")
    timeout = max(0.2, min(float(timeout), 30.0))
    if _dry_run_enabled():
        return _dry_run_result("close_window", title=wtitle, hwnd=wid, pid=pid,
                               process=owner, force=force, timeout=timeout)
    posted = post_close(wid)
    closed, waited, _timed_out = poll_until(
        lambda: not user32.IsWindow(wid), timeout, 0.05
    )
    method = "wm_close"
    if not closed and force:
        if terminate_process(pid):
            method = "terminate_process"
            closed, waited2, _ = poll_until(
                lambda: not user32.IsWindow(wid), 2.0, 0.05
            )
            waited += waited2
        else:
            method = "terminate_failed"
    _audit(
        "close_window",
        {"title": wtitle, "hwnd": wid, "pid": pid, "process": owner,
         "force": force, "posted": bool(posted), "closed": bool(closed),
         "method": method, "waited_s": waited},
    )
    result = {
        "ok": bool(closed),
        "closed": bool(closed),
        "hwnd": wid,
        "title": wtitle,
        "pid": pid,
        "process": owner,
        "posted": bool(posted),
        "method": method,
        "waited_s": waited,
        "force": force,
    }
    if not closed:
        result["hint"] = (
            "window is still open; it may be showing a save dialog. "
            "Pass force=True only for a disposable app (terminates its process)."
        )
    return json.dumps(result, ensure_ascii=False)


@safe
def cursor_pos() -> str:
    """Current cursor position in physical pixels."""
    cx, cy = input_cursor_pos()
    return f"cursor at ({cx}, {cy})"


def _elevated_args() -> list[str]:
    """Original interpreter arguments, so UAC relaunch keeps the same mode."""
    orig = list(getattr(sys, "orig_argv", []) or [])
    if len(orig) > 1:
        args = orig[1:]
        # `python -` / `python -c ...` cannot be replayed as a server command;
        # use the module form instead of preserving stdin/code.
        if args == ["-"] or (args and args[0] == "-c"):
            spec = getattr(__spec__, "name", "") or "wincontrol_mcp.server"
            return ["-m", spec]
        return args
    if sys.argv and sys.argv[0].lower().endswith(".py"):
        return [sys.argv[0]]
    spec = getattr(__spec__, "name", "") or "wincontrol_mcp.server"
    return ["-m", spec]


def relaunch_elevated() -> str:
    """Ask UAC to start this same Python command elevated.

    The new process is intentionally separate: Windows cannot attach an
    already-running MCP stdio session to a fresh elevated process, so the host
    must be restarted as administrator (or use the returned command in an
    elevated terminal). The original interpreter arguments are preserved.
    """
    args = _elevated_args()
    command = subprocess.list2cmdline([sys.executable, *args])
    if _dry_run_enabled():
        return _dry_run_result("relaunch_elevated", command=command,
                               already_elevated=is_elevated())
    if is_elevated():
        return json.dumps(
            {"ok": True, "already_elevated": True, "launched": False,
             "command": command,
             "note": "this server already runs elevated; no UAC prompt was shown"},
            ensure_ascii=False,
        )
    params = subprocess.list2cmdline(args)
    rc = int(shell32.ShellExecuteW(None, "runas", sys.executable, params,
                                   os.getcwd(), 1) or 0)
    launched = rc > 32
    _audit("relaunch_elevated", {"command": command, "return_code": rc,
                                 "launched": launched})
    result = {
        "ok": launched,
        "launched": launched,
        "already_elevated": False,
        "return_code": rc,
        "command": command,
        "note": (
            "UAC prompt opened for a separate elevated process. The current MCP "
            "stdio session stays at its old integrity; restart the MCP host as "
            "administrator to give that session UIPI access."
            if launched else
            "UAC was cancelled or the process could not start; nothing changed. "
            "Run the command from an elevated terminal if needed."
        ),
    }
    return json.dumps(result, ensure_ascii=False)


@server.tool()
@safe
def system_info(action: str = "info") -> str:
    """Screen layout, monitors/DPI, elevation, integrity and cursor.

    action="info" (default): desktop geometry and process state.
    action="relaunch_elevated": ask UAC to relaunch this command elevated,
    preserving the original interpreter arguments.
    """
    action = (action or "info").strip().lower()
    if action in ("relaunch", "relaunch_elevated"):
        return relaunch_elevated()
    if action != "info":
        raise ValueError("action must be info or relaunch_elevated")
    vx, vy, vw, vh = virtual_screen()
    cx, cy = input_cursor_pos()
    return json.dumps(
        {
            "virtual_desktop": {"x": vx, "y": vy, "width": vw, "height": vh},
            "primary_monitor": {"width": primary_screen()[0], "height": primary_screen()[1]},
            "monitors": monitors(),
            "cursor": [cx, cy],
            "dpi_awareness": process_awareness(),
            "elevated": is_elevated(),
            "integrity": current_integrity(),
            "dry_run": _dry_run_enabled(),
        },
        indent=2,
    )


@server.tool()
@safe
def background(
    action: str,
    title: str = "",
    hwnd: int | None = None,
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    double: bool = False,
    path: str = "",
    amount: int = 0,
    keys: list[str] | str = "",
) -> str:
    """Post input into a window without moving the cursor or focusing it.

    action:
      click  - x, y, button (left/right/middle), double
      menu   - path "编辑,全选" via WM_COMMAND
      scroll - amount wheel ticks (positive up), default window center
      key    - keys: "text:..." for literal text, a printable char, or a key
               name (enter/tab/esc/up/.../f1-f24); posted to the control that
               owns keyboard focus in the target's thread, so an inline rename
               or address bar can be committed without the foreground.
               Modifier combos are not supported (posted messages carry no
               keyboard state).
    Use title or hwnd. Conventional Win32 only; Chromium often ignores it.
    """
    action = (action or "").strip().lower()
    if action == "click":
        if x is None or y is None:
            raise ValueError("action='click' requires x and y")
        return bg_click(title, x, y, button=button, double=double, hwnd=hwnd)
    if action == "menu":
        if not path:
            raise ValueError("action='menu' requires path")
        return bg_menu(title, path, hwnd=hwnd)
    if action == "scroll":
        return bg_scroll(title, amount, x, y, hwnd=hwnd)
    if action == "key":
        seq = [keys] if isinstance(keys, str) else list(keys or [])
        if not seq or not all(str(k).strip() for k in seq):
            raise ValueError("action='key' requires keys")
        return bg_key(title, seq, hwnd=hwnd)
    raise ValueError("action must be click, menu, scroll or key")


@server.tool()
@safe
def mouse(
    action: str,
    x: int | None = None,
    y: int | None = None,
    end_x: int | None = None,
    end_y: int | None = None,
    button: str = "left",
    modifiers: list[str] | None = None,
    count: int = 1,
    interval: float = 0.1,
    amount: int = 0,
    steps: int = 12,
) -> str:
    """One mouse tool: click, move, down, up, scroll or drag.

    click: x,y,button,modifiers,count,interval (count=2 for double-click).
    move/down/up: x,y optional; scroll: x,y,amount; drag: x,y -> end_x,end_y.
    Coordinates are virtual-desktop physical pixels.
    """
    action = (action or "").strip().lower()
    if action == "click":
        if x is None or y is None:
            raise ValueError("action='click' requires x and y")
        return click(x, y, button=button, modifiers=modifiers, count=count,
                     interval=interval)
    if action == "move":
        if x is None or y is None:
            raise ValueError("action='move' requires x and y")
        return move(x, y)
    if action == "down":
        return mouse_down(button, x, y)
    if action == "up":
        return mouse_up(button, x, y)
    if action == "scroll":
        if x is None or y is None:
            raise ValueError("action='scroll' requires x and y")
        return scroll(x, y, amount)
    if action == "drag":
        if None in (x, y, end_x, end_y):
            raise ValueError("action='drag' requires x, y, end_x and end_y")
        return drag(x, y, end_x, end_y, steps=steps)
    raise ValueError("action must be click, move, down, up, scroll or drag")


@server.tool()
@safe
def keys(
    action: str,
    keys: list[str] | str = "",
    interval: float = 0.05,
    n: int = 5,
    window: str = "",
    hwnd: int | None = None,
    focus: bool = True,
) -> str:
    """Keyboard combos and sequences.

    action:
      press   - one combo, e.g. "ctrl+c"
      send    - list of combos/text; prefix "text:" for literal text
      hold    - press and keep one key down
      release - release one held key
      repeat  - press one key n times
    """
    action = (action or "").strip().lower()
    seq = [keys] if isinstance(keys, str) else list(keys or [])
    if not seq or not all(str(k).strip() for k in seq):
        raise ValueError("keys is empty")
    one = seq[0] if len(seq) == 1 else ""
    if action == "press":
        if not one:
            raise ValueError("action='press' requires exactly one combo")
        return press_key(one, window=window, hwnd=hwnd, focus=focus)
    if action == "send":
        return send_keys(seq, interval=interval, window=window, hwnd=hwnd, focus=focus)
    if action == "hold":
        if not one:
            raise ValueError("action='hold' requires exactly one key")
        return hold(one, window=window, hwnd=hwnd, focus=focus)
    if action == "release":
        if not one:
            raise ValueError("action='release' requires exactly one key")
        return release(one, window=window, hwnd=hwnd, focus=focus)
    if action == "repeat":
        if not one:
            raise ValueError("action='repeat' requires exactly one key")
        return repeat(one, n=n, interval=interval, window=window, hwnd=hwnd, focus=focus)
    raise ValueError("action must be press, send, hold, release or repeat")


@server.tool()
@safe
def clipboard(action: str = "get", text: str = "") -> str:
    """Read or replace Unicode clipboard text; action get|set.

    get returns "" when no text is present. set replaces the clipboard with
    text (CJK/emoji safe) and returns the character count.
    """
    action = (action or "get").strip().lower()
    if action == "get":
        return clipboard_get()
    if action == "set":
        return clipboard_set(text)
    raise ValueError("action must be get or set")


@server.tool()
@safe
def ui(
    action: str,
    hwnd: int | None = None,
    title: str = "",
    name: str = "",
    role: str | None = None,
    depth: int = 3,
    text_only: bool = True,
    max_nodes: int = 0,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
    timeout: float = 0.0,
    button: str = "left",
    double: bool = False,
    focus: bool = True,
    mode: str = "auto",
    value: str | None = None,
) -> str:
    """UI Automation: tree, find, click, or a pattern action on a background window.

    action tree: depth/text_only/max_nodes (default 400).
    action find: name/role/max_depth/timeout; each candidate reports the UIA
      `patterns` its control exposes.
    action click: physical click when the window can be focused; when the
      foreground is locked it falls back to Invoke/LegacyIAccessible/
      SelectionItem, so a background window can still be operated.
      mode="auto" (default) does that fallback, mode="mouse" keeps the old
      physical-only path (fails when unfocusable), mode="pattern" never
      touches the cursor or the foreground.
    actions invoke/expand/collapse/select/set_value: pure UIA patterns, no
      focus and no mouse - use these while the user is actively using the
      machine and the target window has to stay in the background.
      set_value takes `value`; pass value="" to clear the field. It reads the
      field back: `value` is what the control now holds and `applied` says
      whether it matches, with a `warning` when the control accepted
      SetValue() and ignored it (Explorer's address bar does).
    max_nodes=0 uses 400 for tree and 2000 for find.
    max_depth defaults to 12: WinUI 3 puts real controls (ComboBox items,
    list rows) below 8 levels of ListView/ScrollViewer scaffolding, so 8
    silently lost them. A miss reports the depth it searched.
    """
    action = (action or "").strip().lower()
    if action == "tree":
        return ui_tree(hwnd=hwnd, title=title, depth=depth, text_only=text_only,
                       max_nodes=max_nodes or 400)
    if action in ("find", "click"):
        if not name:
            raise ValueError("name is required for find/click")
        if action == "find":
            return find_element(
                hwnd=hwnd, name=name, role=role, title=title, timeout=timeout,
                max_depth=max_depth, max_nodes=max_nodes or 2000,
            )
        return click_element(
            hwnd=hwnd, name=name, role=role, title=title, button=button,
            double=double, timeout=timeout, focus=focus, mode=mode,
            max_depth=max_depth,
        )
    if action in _PATTERN_ACTIONS:
        if not name:
            raise ValueError(f"name is required for {action}")
        return pattern_element(
            hwnd=hwnd, name=name, role=role, title=title, action=action,
            value=value, timeout=timeout, max_depth=max_depth,
        )
    raise ValueError(
        "action must be tree, find, click, invoke, expand, collapse, select or set_value"
    )


@server.tool()
@safe
def window(
    action: str,
    title: str = "",
    hwnd: int | None = None,
    pid: int | None = None,
    visible_only: bool = True,
    min_width: int = 0,
    min_height: int = 0,
    title_substr: str = "",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    restore: bool = False,
    maximize: bool = False,
    state: str = "normal",
    index: int = 0,
    force: bool = False,
    timeout: float = 3.0,
    tab_title: str = "",
) -> str:
    """Window management: list, focus, rect, state, close, move to monitor,
    or Chromium tabs.

    list: pid/visible_only/min_width/min_height/title_substr.
    focus: restore/maximize; rect: x,y,width,height; state: normal/minimized/maximized;
    close: force/timeout; to_monitor: index (0-based, as system_info reports).
    tabs: Chromium tab_list for hwnd/title; activate_tab: index or tab_title.
    """
    action = (action or "").strip().lower()
    if action == "list":
        return window_list(pid=pid, visible_only=visible_only, min_width=min_width,
                           min_height=min_height, title_substr=title_substr)
    if action == "focus":
        return focus_window(title, restore=restore, maximize=maximize, hwnd=hwnd)
    if action == "rect":
        if None in (x, y, width, height):
            raise ValueError("action='rect' requires x, y, width and height")
        return set_window_rect(title, x, y, width, height, hwnd=hwnd)
    if action == "state":
        return set_window_state(title, state=state, hwnd=hwnd)
    if action == "close":
        return close_window(title, hwnd=hwnd, force=force, timeout=timeout)
    if action in ("to_monitor", "move_to_monitor"):
        return move_to_monitor(title, index=index, hwnd=hwnd)
    if action in ("tabs", "tab_list"):
        browser, _ = _resolve_window(hwnd, title)
        data = chrome_tab_list(browser)
        _audit("tab_list", {"browser_hwnd": browser, "tabs": len(data["tabs"])})
        return json.dumps(data, ensure_ascii=False)
    if action in ("activate_tab", "tab_activate"):
        browser, _ = _resolve_window(hwnd, title)
        dry = _dry_run_enabled()
        kwargs = {"dry_run": True} if dry else {}
        data = chrome_tab_activate(
            browser,
            index=index if not tab_title else None,
            tab_title=tab_title,
            **kwargs,
        )
        _audit("tab_activate", {"browser_hwnd": browser, "hwnd": data["hwnd"],
                                "title": data["title"], "foreground": data["foreground"],
                                "dry_run": bool(data.get("dry_run"))})
        return json.dumps(data, ensure_ascii=False)
    raise ValueError(
        "action must be list, focus, rect, state, close, to_monitor, tabs or activate_tab"
    )


@server.tool()
@safe
def wait(
    action: str,
    title: str = "",
    hwnd: int | None = None,
    state: str = "visible",
    timeout: float = 10.0,
    interval: float = 0.1,
    foreground: bool = False,
) -> str:
    """Wait for a window event: action open|closed|title.

    open: state visible/exists/normal/maximized/minimized; closed: IsWindow gone;
    title: title change, foreground=True follows the foreground window.
    Polling replaces fixed sleep; timeout is clamped by the underlying tool.
    """
    action = (action or "").strip().lower()
    if action == "open":
        return wait_window(title, hwnd=hwnd, state=state, timeout=timeout,
                           interval=interval)
    if action == "closed":
        return wait_window_closed(title, hwnd=hwnd, timeout=timeout, interval=interval)
    if action == "title":
        return wait_title_change(hwnd=hwnd, title=title, timeout=timeout,
                                 interval=interval, foreground=foreground)
    raise ValueError("action must be open, closed or title")


# ---------------------------------------------------------------- assertions

_EXPECT_KINDS = ("window", "element", "region", "process")
_EXPECT_WINDOW_STATES = {"visible", "exists", "normal", "maximized", "minimized"}
# One policy for every probe that cannot decide: retry a few times (a lookup
# can fail transiently) and then say so. Spinning for the caller's whole
# timeout would both hide the infrastructure error and waste the window.
_PROBE_ATTEMPTS = 3


def _poll_sleep(interval: float, deadline: float) -> float:
    """Sleep between polls without overshooting the caller's timeout.

    A plain sleep(interval) lets timeout=0.1 with interval=1.0 run for a full
    second, so the reported elapsed_s no longer matches the requested bound.

    Returns the requested sleep length, clamped to the remaining deadline; it
    is not wall-clock time (a timer can wake late, and sleep_s would then
    under-count, with the overshoot landing in probe_s). Keeping it apart from
    probe time is the point: timeout bounds the polling window, not one probe.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0.0
    slept = min(interval, remaining)
    time.sleep(slept)
    return slept


def _note_poll(stats: dict | None) -> None:
    """Count one poll iteration for the expect() payload."""
    if stats is not None:
        stats["polls"] = stats.get("polls", 0) + 1


def _note_sleep(stats: dict | None, slept: float) -> None:
    """Accumulate real sleeping time, kept apart from probe time."""
    if stats is not None:
        stats["sleep_s"] = stats.get("sleep_s", 0.0) + slept


def _window_actual(hwnd: int | None, title: str) -> dict:
    """Current window row for an expect probe; found=False instead of raising.

    ``decidable`` separates "the window is not there" (decidable=False found,
    no error) from "the query itself failed" (decidable=False + error). The
    second case must never satisfy ``exists=False``.
    """
    if hwnd is not None:
        try:
            if not user32.IsWindow(int(hwnd)):
                return {"found": False, "decidable": True, "hwnd": int(hwnd)}
            wid = int(hwnd)
        except Exception as exc:
            return {
                "found": False,
                "decidable": False,
                "hwnd": hwnd,
                "error": f"{type(exc).__name__}: {exc}",
            }
    else:
        needle = (title or "").strip()
        if not needle:
            return {"found": False, "decidable": False, "error": "pass hwnd or title"}
        try:
            wid = find_window(needle)
        except Exception as exc:
            return {
                "found": False,
                "decidable": False,
                "title": needle,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if wid is None:
            return {"found": False, "decidable": True, "title": needle}
    try:
        return {
            "found": True,
            "decidable": True,
            "hwnd": wid,
            "title": window_title(wid),
            "state": window_state(wid),
            "class": window_class(wid),
            "pid": window_pid(wid),
            "rect": list(window_rect(wid)),
        }
    except Exception as exc:
        return {
            "found": False,
            "decidable": False,
            "hwnd": wid,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _window_ok(actual: dict, exists: bool, state: str, title_contains: str) -> bool:
    # "Could not look" is not "not there": never let a failed query satisfy
    # exists=False, or the assertion would pass precisely when it is blind.
    if actual.get("decidable") is False:
        return False
    if bool(actual.get("found")) != bool(exists):
        return False
    if not exists:
        return True
    current = str(actual.get("state") or "")
    if state == "visible" and current in ("minimized", "hidden", "cloaked"):
        return False
    if state not in ("visible", "exists") and current != state:
        return False
    needle = (title_contains or "").strip().lower()
    if needle and needle not in str(actual.get("title") or "").lower():
        return False
    return True


def _expect_window(
    hwnd: int | None,
    title: str,
    exists: bool,
    state: str,
    title_contains: str,
    timeout: float,
    interval: float,
    stats: dict | None = None,
) -> tuple[bool, dict]:
    """Poll the FULL predicate, not just "the window exists".

    Stopping at first appearance would judge ``state``/``title_contains``
    against a window that has not finished opening, which is exactly the
    false negative a post-action assertion must not produce.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    blind = 0
    while True:
        _note_poll(stats)
        actual = _window_actual(hwnd, title)
        ok = _window_ok(actual, exists, state, title_contains)
        if actual.get("decidable") is False:
            blind += 1
            if blind >= _PROBE_ATTEMPTS or time.monotonic() >= deadline:
                return False, actual
            _note_sleep(stats, _poll_sleep(interval, deadline))
            continue
        blind = 0
        if ok or time.monotonic() >= deadline:
            return ok, actual
        _note_sleep(stats, _poll_sleep(interval, deadline))


def _probe_window(hwnd: int | None, title: str, explain: bool = False) -> dict:
    """Resolve a window for element assertions without raising.

    ``present``: True (with hwnd/title), False (window is gone), None (the
    lookup itself failed). Callers must not treat None as "gone".
    """
    try:
        wid, wtitle = _resolve_window(hwnd, title, explain=explain)
        return {"present": True, "hwnd": int(wid), "title": wtitle}
    except ValueError as exc:
        if getattr(exc, "absent", False):
            return {"present": False, "reason": str(exc)}
        return {"present": None, "error": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:
        return {"present": None, "error": f"{type(exc).__name__}: {exc}"}


def _element_actual(
    wid: int,
    wtitle: str,
    name: str,
    role: str | None,
    exists: bool,
    value: str | None,
    value_contains: str | None,
    want_value: bool,
    max_depth: int,
) -> tuple[bool, dict]:
    """Read the element once and judge it; a failed read is never "absent".

    Shared by the polling loop and the give-up probe so both paths agree on
    what a UIA failure means (found=None + decidable=False, not found=False).
    """
    try:
        read = uia_mod.read_element(
            wid,
            name,
            role=role,
            max_depth=max_depth,
            want_value=want_value,
        )
    except Exception as exc:
        # UIA failure is "could not look", not "the element is gone".
        return False, {
            "found": None,
            "decidable": False,
            "hwnd": wid,
            "window": wtitle,
            "error": f"{type(exc).__name__}: {exc}",
            "candidates": [],
        }
    actual = {
        "found": bool(read["found"]),
        "decidable": True,
        "hwnd": wid,
        "window": wtitle,
        "candidates": read.get("candidates", [])[:3],
    }
    ok = actual["found"] == bool(exists)
    if read["found"]:
        actual["element"] = read["element"]
        if want_value:
            actual["value"] = read.get("value")
            if read.get("value_error"):
                actual["value_error"] = read["value_error"]
            if value is not None:
                ok = ok and read.get("value") == value
            if value_contains is not None:
                ok = ok and value_contains in (read.get("value") or "")
    return ok, actual


def _give_up_element(
    hwnd: int | None,
    title: str,
    probe: dict,
    name: str,
    role: str | None,
    exists: bool,
    value: str | None,
    value_contains: str | None,
    want_value: bool,
    max_depth: int,
) -> tuple[bool, dict, int | None]:
    """Last probe when the polling window is over.

    The explain probe is paid for to get the closest-match hint, but its
    result still has to decide (issue #30):

    * the window appeared right at the deadline -> judge the element there
      instead of claiming "no visible window matching ...";
    * the probe itself failed -> decidable=False with the error, never a
      made-up absence.
    """
    final = _probe_window(hwnd, title, explain=True)
    if final["present"] is None:
        return False, {
            "found": None,
            "decidable": False,
            "hwnd": final.get("hwnd") or hwnd,
            "window": "",
            "error": final.get("error") or "final window probe failed",
            "candidates": [],
            "note": "final window probe failed; cannot decide element absence",
        }, None
    if final["present"] is True:
        wid, wtitle = int(final["hwnd"]), final["title"]
        ok, actual = _element_actual(
            wid, wtitle, name, role, exists, value, value_contains,
            want_value, max_depth,
        )
        if actual.get("decidable") is False:
            actual["note"] = (
                "window appeared on the give-up probe; element read failed"
            )
        elif ok:
            actual["note"] = (
                "window appeared on the give-up probe; assertion held there"
            )
        else:
            actual["note"] = (
                "window appeared on the give-up probe; assertion failed there"
            )
        return ok, actual, wid
    return False, {
        "found": False,
        "decidable": True,
        "hwnd": hwnd,
        "window": "",
        "candidates": [],
        "note": final.get("reason") or probe.get("reason")
        or "target window not found",
    }, None


def _expect_element(
    hwnd: int | None,
    title: str,
    name: str,
    role: str | None,
    exists: bool,
    value: str | None,
    value_contains: str | None,
    timeout: float,
    interval: float,
    max_depth: int,
    stats: dict | None = None,
) -> tuple[bool, dict, int | None]:
    """Assert on a UIA element; the window itself is re-resolved every poll.

    A dialog that has not been created yet is an absent window, not an
    immediate failure: with timeout>0 the loop keeps looking, so
    "click OK on the dialog that is about to open" works.
    """
    if not name.strip():
        raise ValueError("expect(element) needs name")
    # One scan per poll: element identity and value come from the same control,
    # so a rename landing between two scans cannot pair old name with new value.
    want_value = value is not None or value_contains is not None
    deadline = time.monotonic() + max(0.0, timeout)
    wid: int | None = None
    blind = 0
    while True:
        _note_poll(stats)
        probe = _probe_window(hwnd, title)
        if probe["present"] is None:
            # Probe failed: retry a bounded number of times, then report
            # "undecidable" - same policy as window/process, never a guess.
            blind += 1
            if blind >= _PROBE_ATTEMPTS or time.monotonic() >= deadline:
                actual = {
                    "found": None,
                    "decidable": False,
                    "hwnd": probe.get("hwnd"),
                    "error": probe.get("error"),
                    "candidates": [],
                }
                return False, actual, None
            _note_sleep(stats, _poll_sleep(interval, deadline))
            continue
        blind = 0
        if probe["present"] is False:
            # Window absent => element absent (decidable).
            if False == bool(exists):
                actual = {
                    "found": False,
                    "decidable": True,
                    "hwnd": hwnd,
                    "window": "",
                    "candidates": [],
                    "note": "target window not found",
                }
                return True, actual, None
            if time.monotonic() >= deadline:
                return _give_up_element(
                    hwnd, title, probe, name, role, exists, value,
                    value_contains, want_value, max_depth,
                )
            _note_sleep(stats, _poll_sleep(interval, deadline))
            continue
        wid, wtitle = int(probe["hwnd"]), probe["title"]
        ok, actual = _element_actual(
            wid, wtitle, name, role, exists, value, value_contains,
            want_value, max_depth,
        )
        if actual.get("decidable") is False:
            # A failed UIA read is "could not look", not "the element is gone":
            # same fail-fast as before this refactor, never a silent absence.
            return False, actual, wid
        if ok and not exists:
            # exists=False is satisfied by absence; no value criteria to wait for.
            return True, actual, wid
        if ok or time.monotonic() >= deadline:
            return ok, actual, wid
        _note_sleep(stats, _poll_sleep(interval, deadline))


def _expect_region(
    x: int | None,
    y: int | None,
    width: int | None,
    height: int | None,
    baseline: str,
    fingerprint: str,
    changed: bool | None,
    threshold: int,
):
    if None in (x, y, width, height):
        raise ValueError("expect(region) needs x/y/width/height")
    if int(width) <= 0 or int(height) <= 0:
        raise ValueError(
            f"expect(region): width/height must be > 0, got {int(width)}x{int(height)}"
        )
    if changed is not None and not baseline:
        raise ValueError("changed requires baseline")
    if not baseline and not fingerprint:
        raise ValueError("expect(region) needs baseline or fingerprint as the criterion")
    if baseline and fingerprint:
        # An exact fingerprint plus a change check can never both hold: the
        # baseline comparison would have to differ and match at the same time.
        raise ValueError(
            "expect(region): pass either fingerprint (exact pixels) or baseline (diff), not both"
        )
    bbox = (int(x), int(y), int(x) + int(width), int(y) + int(height))
    vx, vy, vw, vh = virtual_screen()
    if (
        bbox[0] < vx
        or bbox[1] < vy
        or bbox[2] > vx + vw
        or bbox[3] > vy + vh
    ):
        raise ValueError(
            f"expect(region): bbox {list(bbox)} is outside the virtual desktop "
            f"({vx}, {vy}, {vw}x{vh})"
        )
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    actual = {
        "bbox": list(bbox),
        "size": list(img.size),
        "fingerprint": vision_mod.fingerprint(img),
    }
    ok = True
    if fingerprint:
        ok = actual["fingerprint"] == fingerprint
    if baseline:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        current = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        try:
            diff = vision_mod.diff(baseline, current, threshold=threshold)
        except (ValueError, OSError) as exc:
            # An unusable baseline is a bad input, not evidence about the
            # screen: returning ok=false would read as "the region changed".
            raise ValueError(
                f"expect(region): baseline is unusable ({type(exc).__name__}: {exc})"
            ) from exc
        actual.update(
            {
                "changed_ratio": diff["changed_ratio"],
                "changed_pixels": diff["changed_pixels"],
                "diff_bbox": diff["bbox"],
                "mean_abs_diff": diff["mean_abs_diff"],
            }
        )
        if changed is not None:
            ok = ok and (bool(diff["changed_pixels"] > 0) == bool(changed))
    return ok, actual, img


def _list_processes() -> tuple[list[dict], str | None]:
    """Image name + pid for every process, or ([], error) when enumeration fails.

    Returning an empty list for a failed ``tasklist`` would make "could not
    look" indistinguishable from "process is gone", which is the one mistake
    an unattended assertion must not make.
    """
    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-200:]
        return [], f"tasklist exited {proc.returncode}: {tail}"
    rows: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [part.strip('"') for part in line.split('","')]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        rows.append({"pid": pid, "name": parts[0]})
    if not rows:
        return [], "tasklist returned no rows"
    return rows, None


def _process_actual(pid: int | None, process: str) -> tuple[bool | None, dict]:
    """Probe one process predicate: True/False found, None when undecidable."""
    name = (process or "").strip().lower()
    rows, error = _list_processes()
    if error:
        actual = {
            "found": None,
            "running": None,
            "decidable": False,
            "enumeration_error": error,
            "matches": [],
        }
        if pid is not None:
            actual["pid"] = int(pid)
        if process:
            actual["process"] = process
        return None, actual
    if pid is not None:
        matches = [row for row in rows if row["pid"] == int(pid)]
    else:
        needle = name if name.endswith(".exe") else name + ".exe"
        matches = [row for row in rows if row["name"].lower() == needle]
    found = bool(matches)
    actual = {"found": found, "running": found, "decidable": True, "matches": matches[:5]}
    if pid is not None:
        actual["pid"] = int(pid)
    if process:
        actual["process"] = process
    return found, actual


def _expect_process(
    pid: int | None,
    process: str,
    running: bool,
    timeout: float,
    interval: float,
    stats: dict | None = None,
) -> tuple[bool, dict]:
    name = (process or "").strip().lower()
    if pid is None and not name:
        raise ValueError("expect(process) needs pid or process")
    deadline = time.monotonic() + max(0.0, timeout)
    attempts = 0
    while True:
        _note_poll(stats)
        found, actual = _process_actual(pid, process)
        attempts += 1
        if found is None:
            # Enumeration unavailable: report "undecidable", never a guess.
            # Retry a few times (tasklist can fail transiently) but do not
            # burn a long timeout spawning a process every interval.
            if attempts >= _PROBE_ATTEMPTS or time.monotonic() >= deadline:
                return False, actual
            _note_sleep(stats, _poll_sleep(interval, deadline))
            continue
        ok = found == bool(running)
        if ok or time.monotonic() >= deadline:
            return ok, actual
        _note_sleep(stats, _poll_sleep(interval, deadline))


@server.tool()
@safe
def expect(
    kind: str,
    hwnd: int | None = None,
    title: str = "",
    exists: bool = True,
    state: str = "visible",
    title_contains: str = "",
    name: str = "",
    role: str | None = None,
    value: str | None = None,
    value_contains: str | None = None,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    baseline: str = "",
    fingerprint: str = "",
    changed: bool | None = None,
    threshold: int = 16,
    pid: int | None = None,
    process: str = "",
    running: bool = True,
    timeout: float = 0.0,
    interval: float = 0.1,
    max_depth: int = uia_mod.DEFAULT_MAX_DEPTH,
    evidence: bool = True,
    raise_on_fail: bool = False,
) -> str:
    """Assert that the UI is in the expected state (read-only).

    kind="window": hwnd or title; checks exists/state/title_contains.
    kind="element": hwnd/title + name/role; checks exists, and with
      value/value_contains reads ValuePattern.Value.
    kind="region": x/y/width/height + fingerprint and/or baseline; changed=True
      means the region differs from baseline, changed=False means it matches.
    kind="process": pid or process image name; checks running.

    Returns {ok, kind, expected, actual, elapsed_s, probe_s, sleep_s, polls};
    on failure it also writes a screenshot + UIA snapshot under var/evidence/
    and adds their paths. probe_s is time spent looking, sleep_s is time spent
    waiting between polls, polls is the number of poll rounds, so
    elapsed_s ~= probe_s + sleep_s; timeout bounds the polling window, not a
    single probe (a UIA scan or tasklist call can outlast it). All timing
    covers the decision only: evidence collection happens afterwards and is
    not part of these fields.
    raise_on_fail=True turns a failed assertion into a ToolError instead.

    timeout>0 polls until the whole predicate holds (window state/title,
    element value, process running), not just until the window appears. For
    kind="element" the target window is resolved on every poll, so a dialog
    that has not opened yet is waited for rather than reported as absent.
    When the probe itself fails (window lookup throws, UIA read throws,
    tasklist unreadable) the result is ok=false with actual.decidable=false -
    "could not look" is never reported as "is not there". Those probes retry
    a few times (interval-spaced, max 3) and then return, so a broken probe
    does not burn the whole timeout.
    Invalid arguments (geometry outside the desktop, missing criterion, both
    hwnd and title, neither hwnd nor title for window/element, unreadable
    baseline) raise a ToolError on purpose: ok=false must only ever mean
    "the UI is not in the expected state" or "the probe could not decide".
    """
    kind = (kind or "").strip().lower()
    if kind not in _EXPECT_KINDS:
        raise ValueError(f"kind must be one of {list(_EXPECT_KINDS)}, got {kind!r}")
    if hwnd is not None and (title or "").strip():
        raise ValueError("pass either hwnd or title, not both")
    if kind in ("window", "element") and hwnd is None and not (title or "").strip():
        # Missing target is a caller mistake, not an undecidable probe.
        raise ValueError(f"expect({kind}) needs hwnd or title")
    if kind == "window":
        state = (state or "visible").strip().lower()
        if state not in _EXPECT_WINDOW_STATES:
            raise ValueError(f"state must be one of {sorted(_EXPECT_WINDOW_STATES)}")
    timeout = max(0.0, min(float(timeout), 120.0))
    interval = max(0.02, min(float(interval), 1.0))
    threshold = max(0, min(int(threshold), 254))
    # The cap used to be 12, which would silently clip a caller that asked for
    # 14 to reach a WinUI item the default could not see (#40). 24 is a sanity
    # bound, not a policy.
    max_depth = max(0, min(int(max_depth), 24))
    started = time.monotonic()
    stats = {"polls": 0, "sleep_s": 0.0}
    wid: int | None = None
    bbox = None
    image = None
    if kind == "window":
        ok, actual = _expect_window(
            hwnd, title, exists, state, title_contains, timeout, interval,
            stats=stats,
        )
        if actual.get("found"):
            wid = int(actual["hwnd"])
            bbox = tuple(actual["rect"]) if actual.get("rect") else None
        expected = {
            "exists": exists,
            "state": state,
            "title_contains": title_contains or None,
        }
    elif kind == "element":
        ok, actual, wid = _expect_element(
            hwnd, title, name, role, exists, value, value_contains,
            timeout, interval, max_depth, stats=stats,
        )
        expected = {
            "exists": exists,
            "name": name,
            "role": role,
            "value": value,
            "value_contains": value_contains,
        }
    elif kind == "region":
        ok, actual, image = _expect_region(
            x, y, width, height, baseline, fingerprint, changed, threshold
        )
        bbox = tuple(actual["bbox"])
        expected = {
            "bbox": list(bbox),
            "fingerprint": fingerprint or None,
            "changed": changed,
            "threshold": threshold,
        }
    else:
        ok, actual = _expect_process(pid, process, running, timeout, interval, stats=stats)
        expected = {"pid": pid, "process": process or None, "running": running}
    # Snapshot the timing before evidence collection: probe_s is "time spent
    # looking", which is what an agent needs to tell "scan was expensive" from
    # "we waited the whole timeout" (timeout bounds polling, not one probe).
    elapsed = time.monotonic() - started
    payload = {
        "ok": bool(ok),
        "kind": kind,
        "decidable": bool(actual.get("decidable", True)),
        "expected": expected,
        "actual": actual,
        "elapsed_s": round(elapsed, 3),
        "probe_s": round(max(0.0, elapsed - stats["sleep_s"]), 3),
        "sleep_s": round(stats["sleep_s"], 3),
        "polls": int(stats["polls"]),
    }
    if not ok and evidence and not _dry_run_enabled():
        payload["evidence"] = _collect_evidence(kind, wid=wid, bbox=bbox, image=image)
    audit_expected = dict(expected)
    if audit_expected.get("value") is not None:
        audit_expected.pop("value")
        audit_expected.update(_text_payload(value))
    if audit_expected.get("value_contains"):
        audit_expected.pop("value_contains")
        audit_expected.update(_text_payload(value_contains))
    _audit(
        "expect",
        {"kind": kind, "ok": bool(ok), "expected": audit_expected,
         "actual_keys": sorted(actual.keys()), "evidence": bool(payload.get("evidence"))},
    )
    text = json.dumps(payload, ensure_ascii=False)
    if not ok and raise_on_fail:
        raise ToolError(text)
    return text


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
    hwnd: int | None = None,
    anchor: str = "auto",
    dry_run: bool = False,
    move_cursor: bool = True,
    restore_cursor: bool = True,
    fail_fast_steps: int = 8,
) -> str:
    """Let the local Dexter-1 0.8B VLA model locate and click for you.

    This is the DEFAULT way to click something you identified visually. Do
    NOT compute pixel coordinates from a screenshot yourself - pass a short
    mouse instruction ("Click the File menu.", "Click the Submit button.")
    and this tool finds the target with the local 0.8B model and executes
    the gesture (left/right click, scroll, move). Keyboard input stays with
    keys/type_text.

    Capture region: `window` (title substring) or `hwnd` focuses that window
    and captures a 1280x800 box over it. `anchor` picks where the box sits:
    "topleft" (old behaviour), "center", or "auto" (default: center when the
    window is larger than the box, otherwise top-left). Explicit x/y/width/
    height captures a 1280x800 box centered on that area; otherwise the
    primary screen's top-left. The box may sit on any monitor (negative
    coordinates too) and is always slid back inside the virtual desktop.

    dry_run=True returns the model's planned target(s) without clicking.
    move_cursor=False clicks without leaving the physical cursor at the
    target. restore_cursor=True (default) puts the cursor back where it
    started when the run fails, times out or is aborted. fail_fast_steps=N
    aborts after N consecutive "impossible"/"none" steps instead of burning
    all of max_seconds; the result then carries an error plus the capture,
    window_rect and window_scale to explain where the target probably was.
    type_after / press_enter type text after the click.
    """
    area = (x, y, width, height)
    max_seconds = max(5.0, min(float(max_seconds), 120.0))
    anchor = (anchor or "auto").strip().lower()
    if anchor not in ("auto", "topleft", "center"):
        raise ValueError("anchor must be 'auto', 'topleft' or 'center'")
    fail_fast_steps = max(1, min(int(fail_fast_steps), 60))
    if window and any(v is not None for v in area):
        raise ValueError("pass either window= or x/y/width/height, not both")
    if hwnd is not None and any(v is not None for v in area):
        raise ValueError("pass either hwnd= or x/y/width/height, not both")
    if hwnd is not None and window:
        raise ValueError("pass either window= or hwnd=, not both")
    if not window and hwnd is None and any(v is not None for v in area) and not all(
        v is not None for v in area
    ):
        raise ValueError("x/y/width/height must be given together")
    if not instruction.strip():
        raise ValueError("instruction is empty")
    # Cheap validation before the 35-55s cold start: a typo in the window
    # title must fail immediately, not after the model has been loaded.
    target_hwnd = None
    if window or hwnd is not None:
        target_hwnd, _target_title = _resolve_window(hwnd, window)
        _ensure_injectable(target_hwnd)

    if _dry_run_enabled():
        _audit(
            "dexter_act",
            {"instruction": instruction, "window": window, "hwnd": target_hwnd,
             "dry_run": True, "skipped": "WINCONTROL_DRY_RUN"},
        )
        return json.dumps(
            {"dry_run": True, "action": "dexter_act", "instruction": instruction,
             "window": window, "hwnd": target_hwnd,
             "note": "WINCONTROL_DRY_RUN=1; Dexter was not invoked"},
            ensure_ascii=False,
        )

    if not os.path.exists(DEXTER_PYTHON) or not os.path.exists(DEXTER_DRIVER):
        raise ToolError(f"Dexter-1 driver/venv not found under {DEXTER_SERVER_DIR}")
    _ensure_dexter_server()
    vx, vy, vw, vh = virtual_screen()
    w, h = min(DEXTER_CAPTURE_W, vw), min(DEXTER_CAPTURE_H, vh)
    if w <= 0 or h <= 0:
        raise ValueError("the virtual desktop is smaller than the capture grid")

    def _place(ax: int, ay: int) -> tuple[int, int]:
        """Slide the w x h capture box so it contains (ax, ay), on desktop."""
        return min(max(ax, vx), vx + vw - w), min(max(ay, vy), vy + vh - h)

    if target_hwnd is not None:
        wid = target_hwnd
        wtitle = window_title(wid)
        if is_minimized(wid):
            # A minimized window has no rendered content; restore before the
            # capture or the model sees the desktop behind it.
            show_window(wid, restore=True)
            time.sleep(0.35)
        left, top, right, bottom = extended_frame_rect(wid)
        if not focus_only(wid):
            time.sleep(0.1)
            if not focus_only(wid):
                raise ToolError(
                    f"could not bring {wtitle!r} to the foreground (SetForegroundWindow "
                    "refused - Windows blocks it while the user is typing or a foreground "
                    "lock is active); dexter_act needs a visible foreground window. For a "
                    "window that must stay in the background use ui(action=\"invoke\" | "
                    "\"select\" | \"expand\" | \"collapse\"/\"set_value\"), which drives UIA "
                    "patterns without focus."
                )
        time.sleep(0.25)
        # A 1280x800 box on the window's top-left misses everything below
        # y=800 on a maximized 1440p screen. Centre it whenever the window is
        # bigger than the box; "topleft" keeps the old menu/tab behaviour.
        win_w, win_h = right - left, bottom - top
        use_center = anchor == "center" or (anchor == "auto" and (win_w > w or win_h > h))
        if use_center:
            cx, cy = _place(left + (win_w - w) // 2, top + (win_h - h) // 2)
        else:
            cx, cy = _place(left, top)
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
        "--fail-fast-steps", str(fail_fast_steps),
        "--out", prefix,
    ]
    if cursor_x is not None and cursor_y is not None:
        argv += ["--cursor-x", str(cursor_x), "--cursor-y", str(cursor_y)]
    if type_after:
        argv += ["--type-after", type_after]
    if press_enter:
        argv.append("--press-enter")
    if dry_run:
        argv.append("--dry-run")
    if not move_cursor:
        argv.append("--hold-cursor")
    start_cursor = input_cursor_pos()
    title_before = window_title(target_hwnd) if target_hwnd is not None else None
    result = None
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
        for line in (proc.stdout or "").splitlines():
            if line.startswith("RESULT_JSON "):
                result = json.loads(line[len("RESULT_JSON "):])
        if result is None:
            tail = (proc.stderr or proc.stdout or "")[-400:]
            raise ToolError(f"dexter_driver exited {proc.returncode} without RESULT_JSON: {tail}")
        payload = dict(result)
        if target_hwnd is not None:
            payload["window_rect"] = list(extended_frame_rect(target_hwnd))
            payload["window_scale"] = dpi_scale(target_hwnd)
            payload["anchor"] = "center" if use_center else "topleft"
        payload["dry_run"] = bool(dry_run)
        payload["title_before"] = title_before
        payload["title_after"] = (
            window_title(target_hwnd)
            if target_hwnd is not None and user32.IsWindow(target_hwnd)
            else None
        )
        try:
            payload["foreground_after"] = _foreground_snapshot()
        except Exception as exc:
            payload["foreground_after"] = {"error": f"{type(exc).__name__}: {exc}"}
        payload["cursor_after"] = list(input_cursor_pos())
        last_gesture = None
        for item in reversed(result.get("executed") or []):
            if item.get("gesture") in ("left_click", "right_click", "scroll"):
                last_gesture = item
                break
        if last_gesture is None:
            # No click/scroll happened (move-only, aborted): nothing to inspect.
            payload["element_after"] = None
            payload["element_after_status"] = "no_gesture"
        else:
            try:
                element = uia_mod.element_from_point(
                    int(last_gesture["x"]), int(last_gesture["y"])
                )
            except Exception as exc:
                payload["element_after"] = None
                payload["element_after_status"] = "uia_unavailable"
                payload["element_after_error"] = f"{type(exc).__name__}: {exc}"
            else:
                payload["element_after"] = element
                if not element:
                    status = "no_element_at_point"
                elif element.get("bbox_hit") is False:
                    # The element UIA named does not contain the click point:
                    # a coordinate-space symptom (mixed DPI), so the name is
                    # not evidence of what was hit (#31).
                    status = "bbox_mismatch"
                elif not element.get("bbox_hit"):
                    # bbox_hit False is handled above; None/absent/0 means there
                    # is no usable bbox: the name came back, but nothing proves
                    # it covers the point.
                    status = "found_unverified"
                else:
                    status = "found"
                payload["element_after_status"] = status
        after_element = payload.get("element_after")
        _audit(
            "dexter_act",
            {
                "instruction": instruction,
                "window": window,
                "hwnd": target_hwnd,
                "capture": [cx, cy, w, h],
                "executed": result.get("executed"),
                "finished": result.get("finished"),
                "aborted": result.get("aborted"),
                "dry_run": dry_run,
                "title_after": payload.get("title_after"),
                "element_after": (
                    after_element.get("name") if isinstance(after_element, dict) else None
                ),
                # bbox_mismatch means the name is not trustworthy, so keep how
                # far off the point was.
                "element_after_offset": (
                    after_element.get("point_offset")
                    if isinstance(after_element, dict)
                    else None
                ),
                "element_after_status": payload.get("element_after_status"),
            },
        )
        return json.dumps(payload, ensure_ascii=False)
    finally:
        # A failed/timeout/aborted run used to leave the cursor wherever the
        # model last swept it. Put it back where the call started.
        if restore_cursor and not dry_run and not (result and result.get("finished")):
            try:
                user32.SetCursorPos(int(start_cursor[0]), int(start_cursor[1]))
            except Exception:
                pass
        # The idle countdown starts when the last call FINISHES, so a long
        # gesture never counts against the 10 minutes.
        _dexter_touch()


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
        err_log = open(SERVER_STDERR_LOG, "a", encoding="utf-8")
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
