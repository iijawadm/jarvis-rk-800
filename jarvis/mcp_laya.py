#!/usr/bin/env python3
"""Standalone Laya System-1 Decision Model MCP Server (stdio JSON-RPC 2.0).

Exposes Jarvis RK 800's warm CUDA/CPU `convaiinnovations/laya` multilingual
System-1 engine directly to OpenCode (alongside `deskdive`, `tine`, and
`jarvis-desktop`) with instant heuristic fallback if the daemon is offline.
"""
from __future__ import annotations

import json
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "laya", "version": "1.0.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "laya_decide",
        "description": (
            "Evaluate a user request or planned Tine/DeskDive action using Laya "
            "(convaiinnovations/laya multilingual System-1 ModernBERT, Apache-2.0). "
            "Returns calibrated `route`, `brain_tier`, `risk_prob`, and `needs_confirm`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text or planned action to classify (EN/AR/multilingual)."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "laya_risk_check",
        "description": (
            "Fast safety gate before executing destructive shell commands or Tine/DeskDive "
            "GUI clicks/typing. Returns `safe`, `needs_confirm`, and calibrated `risk_prob`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Command, typed text, or desktop action to risk-check."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "laya_status",
        "description": "Check live Laya System-1 engine readiness, device (cuda/cpu), load time, and avg latency.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _daemon_call(payload: dict[str, Any], timeout: float = 4.0) -> dict[str, Any] | None:
    try:
        from . import ipc, paths

        sock = paths.socket_path()
        if not sock.exists():
            return None
        conn = ipc.ClientConn(str(sock))
        try:
            if not conn.connect(timeout=1.2):
                return None
            reply = conn.request(payload, timeout=timeout)
        finally:
            conn.close()
        return reply if isinstance(reply, dict) and reply.get("ok") else None
    except Exception:
        return None


def _text_res(obj: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(obj, ensure_ascii=False)}], "isError": is_error}


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "laya_status":
        reply = _daemon_call({"cmd": "decision_status"}, timeout=2.5)
        if reply is not None:
            return _text_res(reply)
        from .engine.laya_decision import LayaDecisionEngine

        return _text_res({"ok": True, "daemon_reachable": False, **LayaDecisionEngine({}).status()})

    if name in ("laya_decide", "laya_risk_check"):
        field = "action" if name == "laya_risk_check" else "text"
        sample = str(args.get(field) or args.get("text") or "").strip()
        if not sample:
            return _text_res({"ok": False, "error": f"missing {field}"}, is_error=True)
        reply = _daemon_call({"cmd": "decision_test", "text": sample}, timeout=5.0)
        if reply is None:
            from .engine.laya_decision import heuristic_decide

            reply = {"ok": True, **heuristic_decide(sample).as_dict()}
        if name == "laya_risk_check":
            return _text_res({
                "ok": True,
                "safe": not bool(reply.get("needs_confirm")),
                "needs_confirm": bool(reply.get("needs_confirm")),
                "risk_prob": reply.get("risk_prob", 0.0),
                "route": reply.get("route", "desktop_action"),
                "engine": reply.get("engine", "heuristic"),
                "device": reply.get("device", "cpu"),
                "latency_ms": reply.get("latency_ms", 0.0),
            })
        return _text_res(reply)

    return _text_res({"ok": False, "error": f"Unknown tool: {name}"}, is_error=True)


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            res = _call_tool(str(params.get("name") or ""), dict(params.get("arguments") or {}))
            _send({"jsonrpc": "2.0", "id": mid, "result": res})
        elif mid is not None:
            _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method: {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
