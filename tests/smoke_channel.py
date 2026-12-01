"""Raw-channel E2E: a hand-rolled JSON-RPC stdio client that expects to
receive the notifications/claude/channel push when an automation fails.

Run: .venv/bin/python tests/smoke_channel.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def send(proc, obj) -> None:
    proc.stdin.write((json.dumps(obj) + "\n").encode())
    await proc.stdin.drain()


async def read_message(proc) -> dict:
    line = await proc.stdout.readline()
    if not line:
        raise RuntimeError("server closed")
    return json.loads(line)


async def main() -> None:
    os.makedirs(os.path.join(PROJ, "data"), exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        os.path.join(PROJ, ".venv/bin/python"), os.path.join(PROJ, "server.py"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ,
             "AUTOMATIONS_DB": os.path.join(PROJ, "data", "channel_smoke.db"),
             "AUTOMATIONS_CONFIG": os.path.join(PROJ, "config.test.json")},
    )
    try:
        await send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {"experimental": {"claude/channel": {}}},
            "clientInfo": {"name": "raw-channel-test", "version": "0"},
        }})
        init_result = await read_message(proc)
        caps = init_result["result"]["capabilities"]
        assert "claude/channel" in (caps.get("experimental") or {}), caps
        print("capability advertised:", caps["experimental"])
        await send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        print("initialized. now creating an automation that will fail fast...")

        await send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "create_automation",
            "arguments": {"spec": {
                "name": "always-fails",
                "fetch": {"url": "http://127.0.0.1:9/x", "mode": "http"},
                "extract": {"type": "css", "selector": "body"},
                "parse": "text",
                "condition": {"op": "==", "value": "x"},
                "every": "30s",
                "on_fire": "stop",
                "note_for_agent": "read-only check",
            }}},
        })
        created = await read_message(proc)
        payload = json.loads(created["result"]["content"][0]["text"])
        assert payload["ok"], payload
        print("created automation:", payload["id"], "|", payload["summary"])

        # Expect the failed-push within ~45s: interval 30s + one tick cycle.
        deadline = asyncio.get_running_loop().time() + 115
        got = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                msg = await asyncio.wait_for(read_message(proc), timeout=8)
            except asyncio.TimeoutError:
                continue
            if msg.get("method") == "notifications/claude/channel":
                got = msg["params"]
                break
        assert got is not None, "expected a notifications/claude/channel push"
        assert got["meta"].get("event") == "failed", got
        assert got["meta"].get("automation_id") == payload["id"], got
        content = got["content"]
        assert "failed" in content.lower() and payload["id"] in content
        print("got channel push with meta:", got["meta"])
        print("content:", content[:220].replace("\n", " | "))
        print("CHANNEL E2E PASSED")
    finally:
        proc.kill()
        await proc.wait()


if __name__ == "__main__":
    asyncio.run(main())
