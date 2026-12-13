"""Smoke-test the wincontrol MCP server over stdio.

Spawns the server, does the MCP handshake, lists tools, and calls the read-only
tools (system_info, window list, screenshot -> saved to the data directory).
No mouse or keyboard events are injected, so it is safe to run anytime.

    python -m wincontrol_mcp.selftest
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
from collections import deque

from wincontrol_mcp.config import PACKAGE_DIR, SELFTEST_IMAGE

SERVER = os.path.join(PACKAGE_DIR, "server.py")


def main() -> int:
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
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
