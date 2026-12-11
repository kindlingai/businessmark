#!/usr/bin/env python3
"""BusinessMark MCP stdio bridge.

A thin, dependency-free MCP (JSON-RPC 2.0 over newline-delimited stdio) server that
exposes ONE BusinessMark task's sandbox tools to an official agent CLI (claude / codex /
agy). It holds no state: every tools/list and tools/call is forwarded over loopback HTTP
to the episode driver (run_subscription_eval.py), which owns the Sandbox, the scripted
UserSimulator, the tool budget, and grading. This keeps the sandbox + grader identical
to the direct-API harness and lets the CLI process restart (session resume) without
losing episode state.

Usage (normally written into a CLI MCP config by the driver):
    python3 businessmark_mcp.py --url http://127.0.0.1:<port> --token <episode-token>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

SERVER_NAME = "businessmark"
SERVER_VERSION = "1.1.0"
DEFAULT_PROTOCOL = "2025-06-18"


def _post(url: str, token: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-BM-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:  # step-reviewer may hold a write for one reviewer turn
        return json.loads(resp.read().decode("utf-8"))


def _reply(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=None, help="Driver URL (falls back to $BM_URL).")
    ap.add_argument("--token", default=None, help="Episode token (falls back to $BM_TOKEN).")
    ap.add_argument("--slot", default=None, help="agy slot id; serve tools only when $BM_SLOT matches.")
    args = ap.parse_args()
    if args.slot is not None and os.environ.get("BM_SLOT") != str(args.slot):
        os.environ.pop("BM_URL", None)
    args.url = args.url or os.environ.get("BM_URL")
    args.token = args.token or os.environ.get("BM_TOKEN") or ""

    tools_cache: list[dict[str, Any]] | None = None

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}
        if msg_id is None:
            # notification (notifications/initialized, cancelled, ...) -> no response
            continue
        try:
            if method == "initialize":
                _reply(msg_id, {
                    "protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                })
            elif method == "ping":
                _reply(msg_id, {})
            elif method == "tools/list":
                if not args.url:
                    tools_cache = []  # registered globally but not inside a BusinessMark episode
                if tools_cache is None:
                    tools_cache = _post(args.url, args.token, "/tools", {})["tools"]
                _reply(msg_id, {"tools": tools_cache})
            elif method == "tools/call":
                res = _post(args.url, args.token, "/call", {
                    "name": params.get("name"),
                    "arguments": params.get("arguments") or {},
                })
                _reply(msg_id, {
                    "content": [{"type": "text", "text": res["text"]}],
                    "isError": bool(res.get("is_error")),
                })
            elif method in ("resources/list", "prompts/list"):
                _reply(msg_id, {method.split("/")[0]: []})
            else:
                _reply(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})
        except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
            _reply(msg_id, error={"code": -32603, "message": f"BusinessMark driver error: {exc}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
