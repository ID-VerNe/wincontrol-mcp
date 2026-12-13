"""Smoke-test the wincontrol MCP server over stdio.

Spawns the server, does the MCP handshake, lists tools, calls read-only tools,
then creates two local probe windows and verifies real text/key/click
injection (including a deliberately stolen focus). The probe windows are
destroyed on exit and create no probe files; the server still appends its usual
audit log, and selftest still writes its usual screenshot.

    python -m wincontrol_mcp.selftest
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
from collections import deque

from wincontrol_mcp.config import PACKAGE_DIR, SELFTEST_IMAGE
from wincontrol_mcp.probe import InjectionProbe
from wincontrol_mcp.win32.input import cursor_pos
from wincontrol_mcp.win32.structures import user32

SERVER = os.path.join(PACKAGE_DIR, "server.py")


def _focus_probe(call_text, probe: InjectionProbe) -> None:
    """Focus an owned probe, tolerating the foreground-lock race."""
    for _ in range(5):
        call_text("window", {"action": "focus", "hwnd": probe.hwnd})
        if probe.is_foreground():
            return
        time.sleep(0.1)
    raise RuntimeError(
        f"probe hwnd {probe.hwnd} did not become foreground; {probe.describe()}"
    )


def _injection_checks(call_text) -> None:
    """Exercise type_text/keys/click against a throwaway Win32 window."""
    target = InjectionProbe("wincontrol selftest target", x=120, y=120)
    intruder: InjectionProbe | None = None
    last: dict = {}
    key_sequence: list[str] = []
    saved_cursor = cursor_pos()
    try:
        target.__enter__()
        _focus_probe(call_text, target)

        def assert_landed(result: dict, label: str) -> None:
            if result.get("warning"):
                raise RuntimeError(f"{label} warning: {result['warning']}")
            fg = result.get("foreground_after_hwnd")
            if fg is not None and int(fg) != int(target.hwnd):
                raise RuntimeError(
                    f"{label} landed on hwnd {fg}, expected {target.hwnd}"
                )

        last["type_text"] = json.loads(
            call_text("type_text", {"text": "hello", "hwnd": target.hwnd})
        )
        if not last["type_text"].get("ok"):
            raise RuntimeError(f"type_text failed: {last['type_text']}")
        assert_landed(last["type_text"], "type_text")

        for combo in ("ctrl+a", "ctrl+l"):
            key_sequence.append(combo)
            last[combo] = json.loads(
                call_text("keys", {"action": "press", "keys": combo, "hwnd": target.hwnd})
            )
            if not last[combo].get("ok"):
                raise RuntimeError(f"press {combo} failed: {last[combo]}")
            assert_landed(last[combo], combo)

        x, y = target.center_screen()
        last["click"] = call_text("mouse", {"action": "click", "x": x, "y": y})
        if "clicked" not in last["click"]:
            raise RuntimeError(f"mouse click failed: {last['click']}")
        time.sleep(0.2)

        state = target.snapshot()
        if "hello" not in state["text"]:
            raise RuntimeError(f"target did not receive typed text: {state}")
        if state["ctrl_a"] < 1:
            raise RuntimeError(f"target did not receive ctrl+a: {state}")
        if state["ctrl_l"] < 1:
            raise RuntimeError(f"target did not receive ctrl+l: {state}")
        if state["clicks"] < 1:
            raise RuntimeError(f"target did not receive a click: {state}")

        # Deliberately steal focus, then send with focus=False. The server must
        # report a landing mismatch instead of silently claiming success.
        intruder = InjectionProbe("wincontrol selftest intruder", x=760, y=120)
        intruder.__enter__()
        _focus_probe(call_text, intruder)
        last["mismatch"] = json.loads(
            call_text("type_text", {"text": "stolen", "hwnd": target.hwnd, "focus": False})
        )
        warning = last["mismatch"].get("warning", "")
        if "not foreground" not in warning:
            raise RuntimeError(f"focus mismatch was not reported: {last['mismatch']}")
        mismatch_fg = last["mismatch"].get("foreground_after_hwnd")
        if mismatch_fg is not None and int(mismatch_fg) != int(intruder.hwnd):
            raise RuntimeError(
                f"focus mismatch landed on hwnd {mismatch_fg}, "
                f"expected intruder {intruder.hwnd}"
            )
        time.sleep(0.2)
        if "stolen" in target.text():
            raise RuntimeError(f"target received stolen text: {target.snapshot()}")
        if "stolen" not in intruder.text():
            raise RuntimeError(f"intruder did not receive the foreground send: {intruder.snapshot()}")

        print(
            "injection checks ok: type_text, ctrl+a, ctrl+l, click, "
            "focus-mismatch warning"
        )
    except Exception as exc:
        print(
            f"injection details: error={exc!r}; "
            f"target={target.describe()}; "
            f"intruder={intruder.describe() if intruder else None}; "
            f"key_sequence={key_sequence}; "
            f"last={json.dumps(last, ensure_ascii=False, default=str)}"
        )
        raise
    finally:
        target.close()
        if intruder:
            intruder.close()
        user32.SetCursorPos(int(saved_cursor[0]), int(saved_cursor[1]))


def main() -> int:
    env = os.environ.copy()
    # The injection checks need real SendInput; a globally exported dry-run
    # would otherwise turn them into no-ops and make the selftest lie.
    env.pop("WINCONTROL_DRY_RUN", None)
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    # Drain stderr in the background so a chatty server can never stall on it.
    # Keep only the tail: a long-running server must not grow this list forever.
    err_chunks: deque[bytes] = deque(maxlen=64)

    def drain():
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            err_chunks.append(chunk)

    threading.Thread(target=drain, daemon=True).start()

    def send(msg: dict) -> None:
        proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def recv() -> dict:
        line = proc.stdout.readline()
        if not line:
            err = b"".join(err_chunks).decode("utf-8", "replace")
            raise RuntimeError(f"server closed stdout; stderr:\n{err}")
        return json.loads(line)

    next_id = 20

    def call_text(name: str, args: dict) -> str:
        nonlocal next_id
        next_id += 1
        send({"jsonrpc": "2.0", "id": next_id, "method": "tools/call",
              "params": {"name": name, "arguments": args}})
        resp = recv()
        result = resp.get("result", {})
        if result.get("isError"):
            raise RuntimeError(f"{name} error: {result}")
        for block in result.get("content", []):
            if block.get("type") == "text":
                return block["text"]
        raise RuntimeError(f"{name} returned no text content: {result}")

    try:
        send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "wincontrol-selftest", "version": "0"},
            },
        })
        init = recv()
        info = init.get("result", {}).get("serverInfo", {})
        print(f"initialize ok: {info}")

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = recv()["result"]["tools"]
        print(f"tools ({len(tools)}): {', '.join(t['name'] for t in tools)}")

        for tool_id, name, args in [
            (3, "system_info", {}),
            (4, "window", {"action": "list"}),
            (5, "screenshot", {}),
        ]:
            send({"jsonrpc": "2.0", "id": tool_id, "method": "tools/call", "params": {"name": name, "arguments": args}})
            resp = recv()
            result = resp.get("result", {})
            if result.get("isError"):
                print(f"{name}: ERROR {result}")
                continue
            for block in result.get("content", []):
                if block.get("type") == "text":
                    print(f"{name}: {block['text']}")
                elif block.get("type") == "image":
                    with open(SELFTEST_IMAGE, "wb") as f:
                        f.write(base64.b64decode(block["data"]))
                    print(f"{name}: image saved -> {SELFTEST_IMAGE} ({len(block['data']) // 1024} KB b64)")

        _injection_checks(call_text)

        # Intentional failure: out-of-bounds click is rejected at validation
        # (no mouse event is sent). The server must return an error result and
        # stay alive for subsequent calls.
        send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
              "params": {"name": "mouse",
                         "arguments": {"action": "click", "x": 999999, "y": 999999}}})
        resp = recv()
        if "error" in resp:
            print(f"error path ok (jsonrpc error): {resp['error']}")
        else:
            result = resp.get("result", {})
            if not result.get("isError"):
                raise RuntimeError(f"expected an error result, got {result}")
            print(f"error path ok (isError): {result['content'][0]['text'][:100]}")

        send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
              "params": {"name": "system_info", "arguments": {}}})
        resp = recv()
        info_text = resp["result"]["content"][0]["text"]
        if '"dry_run"' not in info_text or '"integrity"' not in info_text:
            raise RuntimeError("system_info did not expose dry_run/integrity")
        print(f"server alive after error: {info_text}")

        print("selftest passed")
        return 0
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
