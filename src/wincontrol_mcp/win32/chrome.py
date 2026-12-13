"""Chromium tab discovery and activation.

Chrome and Edge expose each tab as a top-level ``Chrome_WidgetWin_1`` window
whose title is the tab title.  This module prefers the browser's UIA tab strip
when it exposes usable names, then falls back to those top-level windows.
"""

from __future__ import annotations

import time
from difflib import SequenceMatcher

from wincontrol_mcp import uia as uia_mod
from wincontrol_mcp.win32.process import process_image_path
from wincontrol_mcp.win32.window import (
    focus_only,
    foreground_window,
    is_visible,
    list_windows,
    show_window,
    window_class,
    window_pid,
)

CHROMIUM_EXES = {
    "chrome.exe",
    "msedge.exe",
    "chromium.exe",
    "brave.exe",
    "vivaldi.exe",
}
BROWSER_SUFFIXES = (
    " - Google Chrome",
    " - Microsoft Edge",
    " - Chromium",
    " - Brave",
    " - Vivaldi",
)


def _process_name(pid: int) -> str:
    return process_image_path(pid).replace("/", "\\").rsplit("\\", 1)[-1].lower()


def _identity(browser_hwnd: int) -> tuple[int, str]:
    if not browser_hwnd:
        raise ValueError("browser hwnd is required")
    pid = window_pid(browser_hwnd)
    cls = window_class(browser_hwnd)
    exe = _process_name(pid)
    if cls != "Chrome_WidgetWin_1" or exe not in CHROMIUM_EXES:
        raise ValueError(
            "not a Chromium browser window: "
            f"hwnd={browser_hwnd} class={cls!r} process={exe or 'unknown'}"
        )
    return pid, exe


def clean_title(title: str) -> str:
    """Drop the browser suffix while keeping the page title."""
    text = (title or "").strip()
    for suffix in BROWSER_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)].strip()
    return text


def _uia_titles(browser_hwnd: int) -> list[str]:
    """Best-effort tab names from the browser's accessibility tab strip."""
    try:
        data = uia_mod.tree(
            browser_hwnd,
            depth=6,
            text_only=False,
            max_nodes=500,
            include_renderer=False,
        )
    except Exception:
        return []

    names: list[str] = []

    def walk(node: dict) -> None:
        role = str(node.get("role", "")).strip().lower()
        name = clean_title(str(node.get("name", "")))
        if role in {"tab", "tabitem", "pagetab"} and name and name not in names:
            names.append(name)
        for child in node.get("children", []):
            walk(child)

    walk(data.get("tree", {}))
    return names


def _merge_uia_titles(rows: list[dict], names: list[str]) -> list[dict]:
    """Use UIA order only when every named tab maps to a top-level window."""
    if len(names) < 2 or len(names) != len(rows):
        return rows
    used: set[int] = set()
    ordered: list[dict] = []
    for name in names:
        match = None
        for pos, row in enumerate(rows):
            if pos in used:
                continue
            title = clean_title(row["title"])
            if title == name or name in title or title in name:
                match = pos
                break
        if match is None:
            return rows
        used.add(match)
        ordered.append(rows[match])
    return ordered


def tab_list(browser_hwnd: int) -> dict:
    """Return all tabs for a Chromium browser window."""
    pid, exe = _identity(browser_hwnd)
    rows = [
        row
        for row in list_windows(include_hidden=True, dedup=False)
        if row["pid"] == pid
        and row["class"] == "Chrome_WidgetWin_1"
        and row["title"].strip()
        and not row["title"].startswith("DevTools")
    ]
    if not rows:
        raise ValueError(f"no Chromium tabs found for hwnd={browser_hwnd}")

    # Top-level windows are in z-order, which changes when a tab is activated.
    # Use the stable hwnd as the fallback index order so a saved index still
    # points at the same tab after another tab has been selected.
    rows.sort(key=lambda row: row["hwnd"])
    rows = _merge_uia_titles(rows, _uia_titles(browser_hwnd))

    # The foreground tab wins.  Lacking that, keep the caller's hwnd when it is
    # visible, then the first visible (non-minimized) tab.
    fg = int(foreground_window())
    hwnds = {row["hwnd"] for row in rows}
    active = fg if fg in hwnds else None
    if active is None and browser_hwnd in hwnds and is_visible(browser_hwnd):
        active = browser_hwnd
    if active is None:
        visible = [
            row["hwnd"]
            for row in rows
            if is_visible(row["hwnd"]) and row["state"] not in {"hidden", "minimized"}
        ]
        active = visible[0] if visible else rows[0]["hwnd"]

    tabs = []
    for index, row in enumerate(rows):
        tabs.append(
            {
                "index": index,
                "title": clean_title(row["title"]),
                "active": row["hwnd"] == active,
                "hwnd": row["hwnd"],
            }
        )
    return {"browser_hwnd": browser_hwnd, "browser": exe, "tabs": tabs}


def _score(needle: str, title: str) -> float:
    needle = " ".join((needle or "").split()).casefold()
    title = " ".join((title or "").split()).casefold()
    if not needle or not title:
        return 0.0
    if title == needle:
        return 1.0
    if title.startswith(needle):
        return 0.9
    if needle in title:
        return 0.8
    ratio = SequenceMatcher(None, needle, title).ratio()
    return ratio * 0.7 if ratio >= 0.5 else 0.0


def tab_activate(
    browser_hwnd: int,
    index: int | None = None,
    tab_title: str = "",
    dry_run: bool = False,
) -> dict:
    """Activate a tab by zero-based index or title."""
    data = tab_list(browser_hwnd)
    tabs = data["tabs"]
    target = None
    if tab_title.strip():
        scored = [(_score(tab_title, row["title"]), row) for row in tabs]
        scored = [(score, row) for score, row in scored if score > 0]
        if not scored:
            raise ValueError(
                f"tab title {tab_title!r} not found; available: "
                + ", ".join(repr(row["title"]) for row in tabs)
            )
        scored.sort(key=lambda item: item[0], reverse=True)
        target = scored[0][1]
    elif index is not None:
        if index < 0 or index >= len(tabs):
            raise ValueError(f"tab index {index} out of range 0..{len(tabs) - 1}")
        target = tabs[index]
    else:
        raise ValueError("pass index or tab_title")

    if dry_run:
        return {
            "dry_run": True,
            "activated": False,
            "would_activate": True,
            "hwnd": target["hwnd"],
            "index": target["index"],
            "title": target["title"],
            "foreground": False,
        }

    hwnd = target["hwnd"]
    show_window(hwnd, restore=True)
    ok = focus_only(hwnd)
    time.sleep(0.15)
    return {
        "activated": bool(ok),
        "hwnd": hwnd,
        "index": target["index"],
        "title": target["title"],
        "foreground": bool(ok),
    }
