"""UI Automation helpers for the MCP tools.

UIA gives accessibility names, roles and physical-pixel bounding rectangles,
which is far more stable than guessing coordinates from a screenshot. This
module also drives the UIA *patterns* (Invoke, ExpandCollapse, SelectionItem,
Value) so a background window can be operated without stealing the foreground:
Windows refuses ``SetForegroundWindow`` while the user is typing or a
foreground lock is active, but pattern calls reach the target provider
directly and need no focus.

``uiautomation`` is imported lazily so the server still starts without it; the
first UIA call then fails with an install hint instead of a bare
``ModuleNotFoundError``.
"""

from __future__ import annotations

import sys
import time
from collections import deque
from difflib import SequenceMatcher

MIN_SEARCH_SECONDS = 0.6
MAX_NAME_CHARS = 200
MIN_HIT_SCORE = 0.8

# Search depth default: WinUI 3 puts real controls (ComboBox items, list rows)
# below 8 levels of ListView/ScrollViewer/ItemContainer scaffolding - the Windows
# Settings scaling dropdown needs 12 - while a deeper default costs ~30ms.
DEFAULT_MAX_DEPTH = 12

# How long SetValue may take to show up in Value before it counts as a no-op.
VALUE_SETTLE_SECONDS = 0.2

# Getter name -> short label reported to the caller.
PATTERN_GETTERS = (
    ("Invoke", "GetInvokePattern"),
    ("LegacyIAccessible", "GetLegacyIAccessiblePattern"),
    ("ExpandCollapse", "GetExpandCollapsePattern"),
    ("SelectionItem", "GetSelectionItemPattern"),
    ("Selection", "GetSelectionPattern"),
    ("Value", "GetValuePattern"),
    ("Toggle", "GetTogglePattern"),
    ("ScrollItem", "GetScrollItemPattern"),
)

# uiautomation.ExpandCollapseState
STATE_COLLAPSED, STATE_EXPANDED, STATE_PARTIAL, STATE_LEAF = 0, 1, 2, 3
_STATE_NAMES = {0: "collapsed", 1: "expanded", 2: "partially_expanded", 3: "leaf_node"}

# Pattern preference when a click has to be emulated through UIA.
_ACTIVATE_ORDER = (
    ("InvokePattern", "GetInvokePattern", "Invoke"),
    ("LegacyIAccessiblePattern", "GetLegacyIAccessiblePattern", "DoDefaultAction"),
    ("SelectionItemPattern", "GetSelectionItemPattern", "Select"),
)
_INVOKE_ORDER = _ACTIVATE_ORDER[:2]


def _auto():
    try:
        import uiautomation as auto
    except ImportError as exc:
        raise RuntimeError(
            "UI Automation needs the 'uiautomation' package, which is missing for "
            f"{sys.executable}. Install it into that interpreter:\n"
            f'  "{sys.executable}" -m pip install "uiautomation>=2.0.29"\n'
            "or start wincontrol from an environment where 'uv sync' has run."
        ) from exc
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


# A physical point should fall inside the bbox of whatever ControlFromPoint
# returned. When it does not, the provider mapped the point in another space
# (mixed-DPI virtualization being the usual cause) and the element name cannot
# be trusted as "what was clicked" - see issue #31. Two pixels absorb rounding.
POINT_BBOX_TOLERANCE = 2


def point_bbox_hit(
    bbox: list[int] | tuple[int, int, int, int] | None,
    x: int,
    y: int,
    tolerance: int = POINT_BBOX_TOLERANCE,
) -> dict:
    """Check that a queried point falls inside the bbox UIA reported for it.

    Returns ``{}`` when there is no bbox to check, else ``bbox_hit`` plus
    ``point_offset``: how far outside the nearest edge the point is, per axis
    (``[0, 0]`` inside the tolerance). A mismatch is a coordinate-space
    symptom, not proof that the wrong element was returned.
    """
    if not bbox:
        return {}
    left, top, right, bottom = (int(v) for v in bbox)
    if right <= left or bottom <= top:
        # Degenerate rectangle: nothing to test against, and treating it as a
        # miss would flag legitimate elements (_center/_is_visible skip these
        # too).
        return {}
    dx = max(left - x, x - right, 0)
    dy = max(top - y, y - bottom, 0)
    if dx <= tolerance and dy <= tolerance:
        return {"bbox_hit": True, "point_offset": [0, 0]}
    return {"bbox_hit": False, "point_offset": [dx, dy]}


def _children(ctrl) -> list:
    try:
        return list(ctrl.GetChildren())
    except Exception:
        return []


def _pattern(ctrl, getter: str):
    """The pattern object, or None when this control does not provide it."""
    fn = getattr(ctrl, getter, None)
    if fn is None:
        return None
    try:
        return fn()
    except Exception:
        return None


def patterns(ctrl) -> list[str]:
    """Short names of the UIA patterns this control actually supports."""
    return [label for label, getter in PATTERN_GETTERS if _pattern(ctrl, getter) is not None]


def planned_via(action: str, supported: list[str] | tuple[str, ...]) -> str | None:
    """Pattern a dry run would use for ``action``, without touching the element."""
    names = set(supported or ())
    if action in ("click", "invoke"):
        order = ("Invoke", "LegacyIAccessible") + (("SelectionItem",) if action == "click" else ())
        for label in order:
            if label in names:
                return label + "Pattern"
        return None
    simple = {
        "expand": ("ExpandCollapse", "ExpandCollapsePattern"),
        "collapse": ("ExpandCollapse", "ExpandCollapsePattern"),
        "select": ("SelectionItem", "SelectionItemPattern"),
        "set_value": ("Value", "ValuePattern"),
    }
    wanted = simple.get(action)
    if not wanted:
        return None
    return wanted[1] if wanted[0] in names else None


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


def _roots(hwnd: int, include_renderer: bool = True) -> list:
    roots = [_root(hwnd)]
    if include_renderer:
        renderer = renderer_root(hwnd)
        if renderer is not None:
            roots.append(renderer[0])
    return roots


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


def _scan(
    roots: list,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
) -> tuple[list[tuple[float, object]], dict]:
    """Breadth-first search keeping the live controls, best score first."""
    needle = _norm(name)
    if not needle:
        raise ValueError("name is empty")
    from wincontrol_mcp.win32.dpi import virtual_screen

    desktop = virtual_screen()
    budget = max(MIN_SEARCH_SECONDS, float(timeout))
    deadline = time.monotonic() + budget
    max_depth = max(0, int(max_depth))
    max_nodes = max(1, int(max_nodes))
    queue = deque((root, 0) for root in roots)
    rows: list[tuple[float, object]] = []
    scanned = 0
    truncated = False
    depth_reached = 0
    started = time.monotonic()
    while queue:
        if time.monotonic() > deadline:
            truncated = True
            break
        if scanned >= max_nodes:
            truncated = True
            break
        ctrl, level = queue.popleft()
        scanned += 1
        depth_reached = max(depth_reached, level)
        try:
            info = element_info(ctrl, level)
        except Exception:
            continue
        if _is_visible(info, desktop):
            score = _score(info, needle, role)
            if score > 0:
                rows.append((score, ctrl))
        if level < max_depth:
            for child in _children(ctrl):
                queue.append((child, level + 1))
    rows.sort(key=lambda item: item[0], reverse=True)
    stats = {
        "scanned": scanned,
        "truncated": truncated,
        "depth_reached": depth_reached,
        "elapsed_s": round(time.monotonic() - started, 3),
    }
    return rows, stats


def _top(
    rows: list[tuple[float, object]],
    limit: int = 3,
    with_patterns: bool = True,
) -> list[tuple[dict, object]]:
    """Dedup identical elements and keep the best ``limit`` as (info, control)."""
    seen = set()
    out: list[tuple[dict, object]] = []
    for score, ctrl in rows:
        info = element_info(ctrl)
        key = (info["role"], _norm(info["name"]), tuple(info["bbox"] or ()))
        if key in seen:
            continue
        seen.add(key)
        row = dict(info)
        row["score"] = round(score, 3)
        if with_patterns:
            row["patterns"] = patterns(ctrl)
        out.append((row, ctrl))
        if len(out) >= limit:
            break
    return out


def miss_hint(max_depth: int, stats: dict) -> str:
    """Why the scan ended without a hit - and which knob would change that.

    "raise max_depth" is only true when the tree was searched to the requested
    depth. A scan cut short by the time budget or ``max_nodes`` reached a
    shallower level, and telling the caller to raise the depth there sends them
    after the wrong knob (measured: a 40x20 tree stops at depth 10 with the
    default budget).
    """
    scanned = stats.get("scanned")
    reached = stats.get("depth_reached")
    if stats.get("truncated"):
        return (
            f"stopped early after {scanned} nodes (reached depth {reached}) - "
            "raise timeout or max_nodes first, they bound the scan before max_depth does"
        )
    return (
        f"searched to depth {max_depth} ({scanned} nodes) - "
        "raise max_depth if the target sits deeper"
    )


def find_in_roots(
    roots: list,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
) -> dict:
    """Breadth-first search over the given UIA roots."""
    max_depth = max(0, int(max_depth))
    rows, stats = _scan(roots, name, role, timeout, max_depth, max_nodes)
    candidates = [info for info, _ctrl in _top(rows)]
    # Fuzzy-only matches are candidates, not a hit: clicking a guess is worse
    # than reporting the closest three names.
    found = bool(candidates) and candidates[0]["score"] >= MIN_HIT_SCORE
    result = {
        "found": found,
        "candidates": candidates,
        "max_depth": max_depth,
        **stats,
    }
    if found:
        result["element"] = dict(candidates[0])
        result["element"].pop("score", None)
    else:
        result["error"] = (
            f"no visible element matching {name!r}"
            + (f" with role {role!r}" if role else "")
            + "; " + miss_hint(max_depth, stats)
        )
    return result


def find(
    hwnd: int,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
    include_renderer: bool = True,
) -> dict:
    return find_in_roots(
        _roots(hwnd, include_renderer), name, role, timeout, max_depth, max_nodes
    )


def element_from_point(x: int, y: int) -> dict | None:
    """UIA element at a physical desktop point (read-only).

    Returns the same ``role/name/automation_id/bbox`` shape as
    ``element_info`` plus the supported ``patterns``, the queried ``point``,
    and ``bbox_hit`` / ``point_offset`` from ``point_bbox_hit`` (absent when
    the element reports no usable bbox) - so a caller can tell "this is the
    element under the point" from "UIA returned an element whose own bbox does
    not contain the point" (mixed DPI). Returns
    None when the point resolves to no element at all (blank canvas, some
    games). Raises ``RuntimeError`` when UIA itself cannot be queried, so
    callers can tell "pointed at nothing" apart from "could not inspect at
    all".
    """
    try:
        auto = _auto()
        # uiautomation hit-tests through a module-level ControlFromPoint; the
        # Control from GetRootControl() has no such method, which made every
        # real call fail (#33). No known release needs the old path, so a
        # missing function is an error rather than a silent fallback.
        hit_test = getattr(auto, "ControlFromPoint", None)
        if not callable(hit_test):
            raise RuntimeError(
                "uiautomation has no ControlFromPoint; hit-testing needs "
                "uiautomation>=2.0.29"
            )
        ctrl = hit_test(int(x), int(y))
    except Exception as exc:
        raise RuntimeError(
            f"ControlFromPoint({int(x)}, {int(y)}) failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if ctrl is None:
        return None
    info = element_info(ctrl)
    try:
        info["patterns"] = patterns(ctrl)
    except Exception:
        info["patterns"] = []
    info["point"] = [int(x), int(y)]
    info.update(point_bbox_hit(info.get("bbox"), int(x), int(y)))
    return info


def read_element(
    hwnd: int,
    name: str,
    role: str | None = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
    include_renderer: bool = True,
    want_value: bool = False,
) -> dict:
    """One scan for the best match, optionally with its ValuePattern.Value.

    ``find`` and ``value_of`` each re-scan and re-score, so back-to-back calls
    can land on different controls when two scores sit near the threshold.
    Reading element identity and value from the same control keeps an
    assertion self-consistent.
    """
    max_depth = max(0, int(max_depth))
    rows, stats = _scan(
        _roots(hwnd, include_renderer), name, role, 0.0, max_depth, max_nodes
    )
    top = _top(rows, limit=1, with_patterns=False)
    result: dict = {
        "found": False,
        "element": None,
        "candidates": [info for info, _ctrl in _top(rows)[:3]],
        "max_depth": max_depth,
        "stats": stats,
    }
    if not top or top[0][0]["score"] < MIN_HIT_SCORE:
        # expect() decides on this dict, so the depth boundary has to be here
        # too - otherwise a too-shallow assertion reads as "the element is gone".
        result["error"] = (
            f"no visible element matching {name!r}"
            + (f" with role {role!r}" if role else "")
            + "; " + miss_hint(max_depth, stats)
        )
        return result
    info, ctrl = dict(top[0][0]), top[0][1]
    info.pop("score", None)
    result["found"] = True
    result["element"] = info
    if not want_value:
        return result
    pat = _pattern(ctrl, "GetValuePattern")
    if pat is None:
        result["value"] = None
        result["value_error"] = "control has no ValuePattern"
        return result
    try:
        value = pat.Value
    except Exception as exc:
        result["value"] = None
        result["value_error"] = f"{type(exc).__name__}: {exc}"
        return result
    try:
        readonly = bool(pat.IsReadOnly)
    except Exception:
        readonly = None
    result["value"] = None if value is None else str(value)
    result["readonly"] = readonly
    return result


def value_of(
    hwnd: int,
    name: str,
    role: str | None = None,
    timeout: float = 0.0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
    include_renderer: bool = True,
) -> dict:
    """Read ``ValuePattern.Value`` from the best visible match (read-only).

    Thin wrapper over ``read_element`` kept for callers that only need the
    value; ``expect`` uses ``read_element`` directly to avoid a second scan.
    A control without ValuePattern reports ``found=True`` with ``value=None``
    and an explanatory ``error``.
    """
    row = read_element(
        hwnd,
        name,
        role=role,
        max_depth=max_depth,
        max_nodes=max_nodes,
        include_renderer=include_renderer,
        want_value=True,
    )
    if not row["found"]:
        return {
            "found": False,
            "value": None,
            "stats": row["stats"],
            "candidates": row["candidates"][:3],
            "error": row["error"],
        }
    return {
        "found": True,
        "value": row.get("value"),
        "readonly": row.get("readonly"),
        "stats": row["stats"],
        "element": row["element"],
        "error": row.get("value_error"),
    }


# ------------------------------------------------------------- pattern actions

def _unsupported(info: dict, action: str, needed: tuple[str, ...]) -> str:
    supported = ", ".join(info.get("patterns") or []) or "none"
    return (
        f"{info.get('name')!r} ({info.get('role')}) cannot {action}: "
        f"needs {' or '.join(needed)}, supported patterns: {supported}"
    )


def _call(fn, *args) -> tuple[bool, str | None]:
    try:
        ok = fn(*args)
    except Exception as exc:  # COM failures surface as comtypes.COMError
        return False, f"{type(exc).__name__}: {exc}"
    return bool(ok), None


def _activate(ctrl, info: dict, order=_ACTIVATE_ORDER, action: str = "invoke") -> dict:
    """Run the first working activation pattern: a click without a mouse."""
    failures = []
    for label, getter, method in order:
        pat = _pattern(ctrl, getter)
        if pat is None:
            continue
        ok, err = _call(getattr(pat, method))
        if ok:
            result = {"via": label, "ok": True}
            if method == "Select":
                try:
                    result["selected"] = bool(pat.IsSelected)
                except Exception:
                    result["selected"] = None
            return result
        failures.append(f"{label}.{method}: {err or 'returned False'}")
    if failures:
        raise RuntimeError(
            f"pattern activation failed on {info.get('name')!r}: " + "; ".join(failures)
        )
    needed = tuple(label for label, _getter, _method in order)
    raise RuntimeError(_unsupported(info, action, needed))


def _expand_state(pat) -> int | None:
    try:
        return int(pat.ExpandCollapseState)
    except Exception:
        return None


def _expand_collapse(ctrl, info: dict, action: str) -> dict:
    pat = _pattern(ctrl, "GetExpandCollapsePattern")
    if pat is None:
        raise RuntimeError(_unsupported(info, action, ("ExpandCollapsePattern",)))
    wanted = STATE_EXPANDED if action == "expand" else STATE_COLLAPSED
    state = _expand_state(pat)
    state_name = _STATE_NAMES.get(state, str(state))
    if state == wanted:
        return {"via": "ExpandCollapsePattern", "noop": True, "state": state_name}
    fn = pat.Expand if action == "expand" else pat.Collapse
    ok, err = _call(fn)
    if not ok:
        raise RuntimeError(
            f"ExpandCollapsePattern.{fn.__name__}() failed on {info.get('name')!r} "
            f"(state was {state_name})" + (f": {err}" if err else "")
        )
    state = _expand_state(pat)
    return {"via": "ExpandCollapsePattern", "state": _STATE_NAMES.get(state, str(state))}


def _select(ctrl, info: dict) -> dict:
    pat = _pattern(ctrl, "GetSelectionItemPattern")
    if pat is None:
        raise RuntimeError(_unsupported(info, "select", ("SelectionItemPattern",)))
    try:
        already = bool(pat.IsSelected)
    except Exception:
        already = False
    if already:
        return {"via": "SelectionItemPattern", "noop": True, "selected": True}
    ok, err = _call(pat.Select)
    if not ok:
        raise RuntimeError(
            f"SelectionItemPattern.Select() failed on {info.get('name')!r}"
            + (f": {err}" if err else "")
        )
    try:
        selected = bool(pat.IsSelected)
    except Exception:
        selected = None
    return {"via": "SelectionItemPattern", "selected": selected}


def _read_value(pat, want: str, settle: float = VALUE_SETTLE_SECONDS) -> str | None:
    """Read ``pat.Value`` after SetValue, re-reading while it settles.

    Some providers apply the new value asynchronously (a UIA round trip right
    after the call still sees the old text). Poll until it matches, or until
    ``settle`` runs out, so a slow control is not misreported as a no-op.
    """
    readback = None
    deadline = time.monotonic() + settle
    while True:
        try:
            readback = pat.Value
        except Exception:
            return None
        if readback is None or readback.strip() == want.strip():
            return readback
        if time.monotonic() >= deadline:
            return readback
        time.sleep(0.02)


def _set_value(ctrl, info: dict, value: str) -> dict:
    pat = _pattern(ctrl, "GetValuePattern")
    if pat is None:
        raise RuntimeError(_unsupported(info, "set_value", ("ValuePattern",)))
    try:
        readonly = bool(pat.IsReadOnly)
    except Exception:
        readonly = False
    if readonly:
        raise RuntimeError(
            f"{info.get('name')!r} is read-only; ValuePattern.SetValue is refused by the app"
        )
    want = str(value)
    ok, err = _call(pat.SetValue, want)
    if not ok:
        raise RuntimeError(
            f"ValuePattern.SetValue() failed on {info.get('name')!r}"
            + (f": {err}" if err else "")
        )
    readback = _read_value(pat, want)
    # `applied` is None when the control exposes no readable Value: a silent
    # no-op must not be reported as success, but neither is "cannot check" a
    # failure. Explorer's address bar accepts SetValue and keeps its text
    # (verified 2026-12-14), which is exactly the case this flag catches.
    applied = None if readback is None else readback.strip() == want.strip()
    return {"via": "ValuePattern", "value": readback, "applied": applied}


def act(
    hwnd: int,
    name: str,
    action: str,
    role: str | None = None,
    value: str | None = None,
    timeout: float = 0.0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = 2000,
    include_renderer: bool = True,
) -> dict:
    """Drive one element through UIA patterns; no focus, no mouse, no z-order change.

    ``action`` is one of click/invoke/expand/collapse/select/set_value.
    ``click`` picks the first activation pattern that works (Invoke ->
    LegacyIAccessible -> SelectionItem), which is what makes a background
    window usable while the user keeps typing. ``set_value`` needs ``value``
    (an empty string clears the field).
    """
    action = (action or "").strip().lower()
    if action not in ("click", "invoke", "expand", "collapse", "select", "set_value"):
        raise ValueError(f"unknown pattern action: {action!r}")
    if action == "set_value" and value is None:
        raise ValueError("value is required for set_value")
    max_depth = max(0, int(max_depth))
    rows, stats = _scan(
        _roots(hwnd, include_renderer), name, role, timeout, max_depth, max_nodes
    )
    top = _top(rows, limit=1, with_patterns=False)
    if not top or top[0][0]["score"] < MIN_HIT_SCORE:
        cands = ", ".join(
            f"{info['name']!r} ({info['role']}, score={info['score']})"
            for info, _ctrl in _top(rows)[:3]
        )
        raise RuntimeError(
            f"no visible element matching {name!r}"
            + (f" with role {role!r}" if role else "")
            + f" in hwnd {hwnd}"
            + (f"; closest: {cands}" if cands else "")
            + "; " + miss_hint(max_depth, stats)
        )
    info, ctrl = dict(top[0][0]), top[0][1]
    info["patterns"] = patterns(ctrl)
    info.pop("score", None)
    if action in ("click", "invoke"):
        order = _ACTIVATE_ORDER if action == "click" else _INVOKE_ORDER
        result = _activate(ctrl, info, order, action)
    elif action in ("expand", "collapse"):
        result = _expand_collapse(ctrl, info, action)
    elif action == "select":
        result = _select(ctrl, info)
    else:
        result = _set_value(ctrl, info, "" if value is None else value)
    return {
        "hwnd": hwnd,
        "action": action,
        "element": info,
        "patterns": info["patterns"],
        "stats": stats,
        **result,
    }
