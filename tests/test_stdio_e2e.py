"""Subprocess stdio JSON-RPC smoke test for glofas-mcp."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def test_stdio_jsonrpc_initialize_list_and_call_tool(tmp_path: Path) -> None:
    """Spawn `python -m glofas_mcp` over stdio and verify clean JSON-RPC framing."""
    env = os.environ.copy()
    env["GLOFAS_CACHE_DIR"] = str(tmp_path / "cache")

    proc = subprocess.Popen(
        [sys.executable, "-m", "glofas_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None

    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-stdio", "version": "0.1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()

        init_line = proc.stdout.readline()
        assert init_line, "Server closed stdout before responding to initialize."
        init_resp = json.loads(init_line)
        assert init_resp["id"] == 1
        assert "result" in init_resp
        assert init_resp["result"]["serverInfo"]["name"] == "glofas-mcp"

        # Send initialized notification
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        proc.stdin.flush()

        # Request tools/list
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
        )
        proc.stdin.flush()
        tools_resp = json.loads(proc.stdout.readline())
        assert tools_resp["id"] == 2
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert len(names) == 8
        assert "glofas_request_forecast" in names
        assert "glofas_list_cached_forecasts" in names

        # Call glofas_list_cached_forecasts over stdio
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "glofas_list_cached_forecasts",
                        "arguments": {},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        call_resp = json.loads(proc.stdout.readline())
        assert call_resp["id"] == 3
        assert call_resp["result"].get("isError", False) is False
        structured = call_resp["result"]["structuredContent"]
        assert structured["count"] == 0
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
