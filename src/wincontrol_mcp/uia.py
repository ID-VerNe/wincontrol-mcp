"""Read-only UI Automation helpers for the MCP tools.

UIA gives accessibility names, roles and physical-pixel bounding rectangles,
which is far more stable than guessing coordinates from a screenshot. The
module is imported lazily so the server still starts when the optional
``uiautomation`` package is missing.
"""

from __future__ import annotations

import time
from collections import deque
from difflib import SequenceMatcher

MIN_SEARCH_SECONDS = 0.6
MAX_NAME_CHARS = 200


def _auto():
    import uiautomation as auto

    auto.SetGlobalSearchTimeout(2)
    return auto


def role_name(control_type: str) -> str:
    """'ButtonControl' -> 'Button'; keeps unknown types intact."""
    text = (control_type or "").strip()
    if text.lower().endswith("control"):
        text = text[:-7]
    return text or "Unknown"


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _bbox(ctrl) -> tuple[int, int, int, int] | None:
    try:
        rect = ctrl.BoundingRectangle
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        return None


def _center(bbox: tuple[int, int, int, int] | None) -> list[int] | None:
    if not bbox:
        return None
    left, top, right, bottom = bbox
    if right <= left or bottom <= top:
        return None
    return [(left + right) // 2, (top + bottom) // 2]


def _children(ctrl) -> list:
    try:
        return list(ctrl.GetChildren())
    except Exception:
        return []


def element_info(ctrl, depth: int = 0) -> dict:
    try:
        name = ctrl.Name or ""
    except Exception:
        name = ""
    try:
        automation_id = ctrl.AutomationId or ""
    except Exception:
        automation_id = ""
    try:
        control_type = ctrl.ControlTypeName or ""
    except Exception:
        control_type = ""
    bbox = _bbox(ctrl)
    return {
        "role": role_name(control_type),
        "name": name if len(name) <= MAX_NAME_CHARS else name[: MAX_NAME_CHARS - 1] + "…",
        "name_len": len(name),
        "automation_id": automation_id,
        "bbox": list(bbox) if bbox else None,
        "center": _center(bbox),
        "depth": depth,
    }


def _is_visible(info: dict, desktop: tuple[int, int, int, int]) -> bool:
    bbox = info.get("bbox")
    if not bbox:
        return False
    vx, vy, vw, vh = desktop
    left, top, right, bottom = bbox
    if right <= left or bottom <= top:
        return False
    return right > vx and bottom > vy and left < vx + vw and top < vy + vh


def renderer_root(hwnd: int):
    """Return (UIA control, child hwnd) for Chromium's render widget."""
    from wincontrol_mcp.win32.window import child_windows

    for child in child_windows(hwnd, "Chrome_RenderWidgetHostHWND"):
        try:
            return _auto().ControlFromHandle(child), child
        except Exception:
            continue
    return None


def _root(hwnd: int):
    return _auto().ControlFromHandle(hwnd)


def tree(
    hwnd: int,
    depth: int = 3,
    text_only: bool = True,
    max_nodes: int = 400,
    include_renderer: bool = True,
) -> dict:
    """Nested accessibility tree, capped at ``max_nodes``."""
    depth = max(0, min(int(depth), 12))
    max_nodes = max(1, int(max_nodes))
    root = _root(hwnd)
    state = {"nodes": 0, "truncated": False}

    def build(ctrl, level: int) -> dict:
        state["nodes"] += 1
        node = element_info(ctrl, level)
        node["children"] = []
        if level >= depth:
            return node
        for child in _children(ctrl):
            if state["nodes"] >= max_nodes:
                state["truncated"] = True
                break
            kid = build(child, level + 1)
            if not text_only or kid["name"] or kid["children"]:
                node["children"].append(kid)
        return node

    result = build(root, 0)
    if include_renderer and depth > 0:
        renderer = renderer_root(hwnd)
        if renderer is not None:
            ctrl, child_hwnd = renderer
            if state["nodes"] < max_nodes:
                state["nodes"] += 1
                pane = element_info(ctrl, 1)
                pane["renderer_hwnd"] = child_hwnd
                pane["children"] = []
                if depth > 1:
                    for child in _children(ctrl):
                        if state["nodes"] >= max_nodes:
                            state["truncated"] = True
                            break
                        kid = build(child, 2)
                        if not text_only or kid["name"] or kid["children"]:
                            pane["children"].append(kid)
                result["children"].append(pane)

    return {
        "hwnd": hwnd,
        "depth": depth,
        "text_only": text_only,
        "nodes": state["nodes"],
        "truncated": state["truncated"],
        "tree": result,
    }


def _role_matches(info_role: str, wanted: str | None) -> bool:
    if not wanted:
        return True
    return _norm(role_name(wanted)) == _norm(info_role)


def _score(info: dict, needle: str, role: str | None) -> float:
    if not _role_matches(info["role"], role):
        return 0.0
    name = _norm(info["name"])
    if not name:
        return 0.0
    if name == needle:
        return 1.0
    if name.startswith(needle):
        return 0.9
    if needle in name:
        return 0.8
    ratio = SequenceMatcher(None, needle, name).ratio()
    return ratio * 0.7 if ratio >= 0.45 else 0.0


def _dedup(rows: list[tuple[float, dict]]) -> list[dict]:
    seen = set()
    out = []
    for score, info in rows:
        key = (info["role"], _norm(info["name"]), tuple(info["bbox"] or ()))
        if key in seen:
            continue
        seen.add(key)
        row = dict(info)
        row["score"] = round(score, 3)
        out.append(row)
    return out


def find_in_roots(
    roots: list,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = 8,
    max_nodes: int = 2000,
) -> dict:
    """Breadth-first search over the given UIA roots."""
    needle = _norm(name)
    if not needle:
        raise ValueError("name is empty")
    from wincontrol_mcp.win32.dpi import virtual_screen

    desktop = virtual_screen()
    deadline = time.monotonic() + max(MIN_SEARCH_SECONDS, float(timeout))
    queue = deque((root, 0) for root in roots)
    matches: list[tuple[float, dict]] = []
    scanned = 0
    truncated = False
    while queue:
        if time.monotonic() > deadline:
            truncated = True
            break
        if scanned >= max_nodes:
            truncated = True
            break
        ctrl, level = queue.popleft()
        scanned += 1
        try:
            info = element_info(ctrl, level)
        except Exception:
            continue
        if _is_visible(info, desktop):
            score = _score(info, needle, role)
            if score > 0:
                matches.append((score, info))
        if level < max_depth:
            for child in _children(ctrl):
                queue.append((child, level + 1))
    matches.sort(key=lambda item: item[0], reverse=True)
    candidates = _dedup(matches)[:3]
    elapsed = round(max(0.0, time.monotonic() - (deadline - max(MIN_SEARCH_SECONDS, float(timeout)))), 3)
    # Fuzzy-only matches are candidates, not a hit: clicking a guess is worse
    # than reporting the closest three names.
    found = bool(candidates) and candidates[0]["score"] >= 0.8
    result = {
        "found": found,
        "candidates": candidates,
        "scanned": scanned,
        "truncated": truncated,
        "elapsed_s": elapsed,
    }
    if found:
        result["element"] = dict(candidates[0])
        result["element"].pop("score", None)
    else:
        result["error"] = f"no visible element matching {name!r}" + (
            f" with role {role!r}" if role else ""
        )
    return result


def find(
    hwnd: int,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = 8,
    max_nodes: int = 2000,
    include_renderer: bool = True,
) -> dict:
    roots = [_root(hwnd)]
    if include_renderer:
        renderer = renderer_root(hwnd)
        if renderer is not None:
            roots.append(renderer[0])
    return find_in_roots(roots, name, role, timeout, max_depth, max_nodes)
