#!/usr/bin/env python3
"""Lightweight Tine MCP Server (stdio JSON-RPC 2.0) for OpenCode.

Exposes our accelerated zero-subprocess Tine engine (in-process Gio D-Bus +
warm `tine-inputd` Unix socket) directly to OpenCode alongside `laya` and
`deskdive`, with built-in Laya System-1 risk gating on typed input.
"""
from __future__ import annotations

import base64
import json
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "tine", "version": "1.0.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "tine_windows",
        "description": "List open desktop windows (title, wm_class, focused, geometry) in ~1ms via Gio D-Bus.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "tine_focus",
        "description": "Raise and focus a window matching `query` via Gio D-Bus.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Window title or app class substring."}},
            "required": ["query"],
        },
    },
    {
        "name": "tine_observe",
        "description": "Capture the live Wayland screen via Tine zero-popup capture (returns PNG base64 + focused window).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "tine_click",
        "description": "Click normalized [0..1] screen coordinates via warm tine-inputd socket (<1ms IPC).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Normalized X [0..1]."},
                "y": {"type": "number", "description": "Normalized Y [0..1]."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "tine_type",
        "description": "Type text via warm tine-inputd socket (automatically risk-checked by Laya System-1).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "allow_high_risk": {"type": "boolean", "default": False},
            },
            "required": ["text"],
        },
    },
    {
        "name": "tine_key",
        "description": "Press a key or chord (e.g. 'Return', 'ctrl+l', 'Page_Down') via warm tine-inputd socket.",
        "inputSchema": {
            "type": "object",
            "properties": {"chord": {"type": "string", "description": "Key or '+'-joined chord."}},
            "required": ["chord"],
        },
    },
    {
        "name": "tine_hide_cursor",
        "description": "Immediately hide the Tine / Jarvis visual AI cursor overlay.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

_CLIENT = None


def _client():
    global _CLIENT
    if _CLIENT is None:
        from .engine.deskdive_bridge import DeskDiveLiveClient

        _CLIENT = DeskDiveLiveClient(engine="tine")
    return _CLIENT


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    c = _client()
    try:
        if name == "tine_windows":
            wins = c._tine_list_windows_fast() or []
            return {"content": [{"type": "text", "text": json.dumps(wins, ensure_ascii=False)}]}
        if name == "tine_focus":
            res = c.act({"focus": str(args.get("query") or "")})
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}
        if name == "tine_observe":
            obs = c.observe(max_size=(1280, 720))
            return {
                "content": [
                    {"type": "image", "data": base64.b64encode(obs["png"]).decode("ascii"), "mimeType": "image/png"},
                    {"type": "text", "text": json.dumps({
                        "width": obs.get("width"),
                        "height": obs.get("height"),
                        "window": obs.get("window"),
                        "dt_ms": round(float(obs.get("dt_ms", 0.0)), 1),
                    }, ensure_ascii=False)},
                ]
            }
        if name == "tine_click":
            res = c.act({
                "click": {
                    "target": {"point": {"x": float(args["x"]), "y": float(args["y"])}},
                    "button": str(args.get("button") or "left"),
                    "count": 2 if args.get("double") else 1,
                }
            })
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}
        if name == "tine_type":
            txt = str(args.get("text") or "")
            if not args.get("allow_high_risk"):
                dec = c._laya_decide_action(txt)
                if dec.get("needs_confirm"):
                    return {
                        "content": [{"type": "text", "text": json.dumps({
                            "ok": False,
                            "blocked_by": "laya",
                            "risk_prob": dec.get("risk_prob"),
                            "error": "High-risk input blocked by Laya System-1; confirm first.",
                        })}],
                        "isError": True,
                    }
            res = c.act({"text": txt})
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}
        if name == "tine_key":
            chord = [k.strip() for k in str(args.get("chord") or "Return").split("+") if k.strip()]
            res = c.act({"key": {"chord": chord}})
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}
        if name == "tine_hide_cursor":
            from .engine import vcursor_client

            vcursor_client.hide()
            try:
                c._gio_dbus_call("/org/cua/WinRects", "org.cua.WinRects", "HideCursor")
            except Exception:
                pass
            return {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    except Exception as exc:
        return {"content": [{"type": "text", "text": f"Tine tool {name} failed: {exc}"}], "isError": True}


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
