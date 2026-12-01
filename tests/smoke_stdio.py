"""End-to-end smoke test: drive the real server over stdio with an MCP client.

Temporary harness used during development; run with:
    .venv/bin/python tests/smoke_stdio.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main() -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=os.path.abspath(".venv/bin/python"),
        args=[os.path.abspath("server.py")],
        env={
            "AUTOMATIONS_DB": os.path.abspath("data/smoke.db"),
            "AUTOMATIONS_CONFIG": os.path.abspath("config.test.json"),
        },
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            caps = session.server_capabilities
            assert caps.experimental and "claude/channel" in caps.experimental, caps.experimental
            print("channel capability:", caps.experimental["claude/channel"])
            instructions = "_not captured_"
            tools = await session.list_tools()
            print("tools:", [t.name for t in tools.tools])
            assert {t.name for t in tools.tools} == {
                "create_automation", "get_automation", "list_automations", "delete_automation"}

            result = await session.call_tool("list_automations", {"automations": []} if False else {})
            payload = json.loads(result.content[0].text)
            assert payload["ok"] is True and payload["automations"] == []
            print("list_automations ok:", payload)

            result = await session.call_tool("create_automation", {
                "spec": {
                    "name": "smoke watch",
                    "fetch": {"url": "https://httpbin.org/get", "mode": "http"},
                    "extract": {"type": "jsonpath", "selector": "url"},
                    "parse": "text",
                    "condition": {"op": "contains", "value": "httpbin"},
                    "every": "1m",
                    "on_fire": "stop",
                }, "test_only": True})
            payload = json.loads(result.content[0].text)
            assert payload["ok"] is True, payload
            print("test_only:", {k: payload[k] for k in ("ok", "condition_met", "error")})

            result = await session.call_tool("create_automation", {
                "spec": {
                    "name": "smoke watch",
                    "fetch": {"url": "http://127.0.0.1:9/x", "mode": "http"},
                    "extract": {"type": "css", "selector": "body"},
                    "parse": "text",
                    "condition": {"op": "==", "value": "x"},
                    "every": "30s",
                }})
            payload = json.loads(result.content[0].text)
            automation_id = payload["id"]
            print("created:", automation_id, "ok:", payload["ok"])
            got = await session.call_tool("get_automation", {"id": automation_id})
            got_payload = json.loads(got.content[0].text)
            assert got_payload["ok"] is True
            assert got_payload["status"] == "active"
            # the give-up event takes 3 consecutive errors x 30s + tick cycle
            for _ in range(45):
                await asyncio.sleep(3)
                got = await session.call_tool("get_automation", {"id": automation_id})
                got_payload = json.loads(got.content[0].text)
                if got_payload["status"] != "active":
                    break
            print("after schedule: status:", got_payload["status"],
                  "| error:", (got_payload["last_error"] or "none")[:80])
            assert got_payload["status"] == "failed", got_payload["status"]
            deleted = await session.call_tool("delete_automation", {"id": automation_id})
            payload = json.loads(deleted.content[0].text)
            assert payload["ok"] is True
            print("deleted ok")
    print("SMOKE TEST PASSED")


if __name__ == "__main__":
    asyncio.run(main())
