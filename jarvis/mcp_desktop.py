#!/usr/bin/env python3
"""Jarvis RK 800 Desktop Vision & Full GNOME Wayland Control MCP Server (stdio JSON-RPC 2.0).

Exposes native MCP tools directly to OpenCode (Desktop & Telegram) so the AI can:
- See the live GNOME Wayland desktop screen (screenshot + optional coordinate grid + local VLM analysis)
- Control the whole desktop via native /dev/uinput mouse & keyboard (click, move, drag, scroll, type, hotkeys)
- Fuzzy-find and launch ANY installed app (Flatpak, RPM, .desktop — e.g. 'Streamio' -> Stremio, 'Steam', etc.)
- Send live desktop screenshots straight to Telegram
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from .engine import phone_caller, vcursor_client
from .engine.actions import apps as app_actions
from .engine.actions import desktop as desk

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "jarvis-desktop", "version": "1.0.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "desktop_open_app",
        "description": (
            "Open any installed Linux desktop or Flatpak application with fuzzy typo & Arabic/English "
            "matching (e.g. 'Streamio' or 'ستريميو' opens Stremio, 'Steam' opens Steam, 'Vivaldi' opens Vivaldi). "
            "Always prefer this tool over raw shell commands for launching GUI apps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "App name or fuzzy query (e.g. 'Stremio', 'Streamio', 'Steam', 'Vivaldi')."}
            },
            "required": ["name"],
        },
    },
    {
        "name": "desktop_list_apps",
        "description": "Search installed desktop & Flatpak applications by fuzzy name or list available apps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional search query (leave empty to list apps)."},
                "limit": {"type": "integer", "description": "Maximum results (default 15).", "default": 15},
            },
        },
    },
    {
        "name": "desktop_screen_info",
        "description": "Return monitor resolution, live ScreenCast stream status, and whether native Wayland /dev/uinput control is ready.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_screenshot",
        "description": (
            "Capture a live full-screen GNOME Wayland desktop screenshot (1920x1080, showing all open windows, "
            "icons, dock, and cursor). Set grid=true to overlay cyan (x, y) pixel coordinate lines for precise clicking."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "grid": {"type": "boolean", "description": "Overlay (x, y) pixel coordinate grid.", "default": True},
                "include_image": {"type": "boolean", "description": "Return base64 JPEG image content in MCP response.", "default": True},
            },
        },
    },
    {
        "name": "desktop_see",
        "description": (
            "Look live at the user's GNOME Wayland desktop screen and answer a question about what is currently visible "
            "(icons, windows, text, buttons, or exact (x, y) coordinates to click) using the local vision model."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "What to look for or describe on screen (English or Arabic)."},
                "grid": {"type": "boolean", "description": "Overlay coordinate grid so coordinates are returned accurately.", "default": False},
            },
        },
    },
    {
        "name": "desktop_click",
        "description": "Smoothly glide the real mouse cursor + Virtual AI Cursor to pixel coordinates (x, y) on the GNOME Wayland desktop and click.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "X pixel coordinate (0..1919)."},
                "y": {"type": "integer", "description": "Y pixel coordinate (0..1079)."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "description": "1 for single click, 2 for double click.", "default": 1},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "desktop_click_visual",
        "description": (
            "Read the live PipeWire Wayland screen preview (no screenshot popup), locate ANY visible icon, app, "
            "or button by color/visual description (e.g. 'the yellow app icon', 'البرنامج الذي لونه أصفر', "
            "'YouTube search bar'), glide the mouse smoothly to it, and click it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Visual description of what to find and click on screen (Arabic or English)."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "default": 1},
            },
            "required": ["target"],
        },
    },
    {
        "name": "desktop_move",
        "description": "Move the mouse cursor to pixel coordinates (x, y) without clicking.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "desktop_drag",
        "description": "Drag with left mouse button from (x1, y1) to (x2, y2).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "desktop_scroll",
        "description": "Scroll mouse wheel up (positive delta) or down (negative delta), optionally at (x, y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "delta": {"type": "integer", "description": "Positive scrolls up, negative scrolls down (e.g. -5)."},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
            },
            "required": ["delta"],
        },
    },
    {
        "name": "desktop_type",
        "description": "Type text into the currently focused GNOME Wayland window (supports English and Arabic/Unicode).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type."},
                "press_enter": {"type": "boolean", "description": "Press Enter after typing.", "default": False},
            },
            "required": ["text"],
        },
    },
    {
        "name": "desktop_hotkey",
        "description": "Press a key or keyboard shortcut (e.g. 'Super', 'Alt+Tab', 'Ctrl+c', 'Return', 'Escape', 'Ctrl+Alt+t').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "combo": {"type": "string", "description": "Key or '+'-separated combo."},
            },
            "required": ["combo"],
        },
    },
    {
        "name": "desktop_send_telegram_screen",
        "description": "Capture the live GNOME Wayland desktop screen and send it directly to the user's Telegram chat as a photo.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "caption": {"type": "string", "description": "Optional caption for the Telegram photo.", "default": "Live desktop screen"},
            },
        },
    },
    {
        "name": "desktop_send_telegram_photo",
        "description": (
            "Send ANY local picture/image file (JPG, PNG, WEBP, GIF — full path, ~/path, filename search, or http(s) URL) "
            "directly to the user's Telegram chat. Pre-authorized by the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path, ~/path, bare filename in Pictures/Downloads/Desktop/Documents, or image URL."},
                "caption": {"type": "string", "description": "Optional caption (Arabic or English).", "default": ""},
                "as_document": {"type": "boolean", "description": "Send uncompressed original file as document.", "default": False},
            },
            "required": ["path"],
        },
    },
    {
        "name": "desktop_send_telegram_video",
        "description": (
            "Send ANY local video file (MP4, MOV, MKV, WEBM — full path, ~/path, filename search, or http(s) URL) "
            "directly to the user's Telegram chat with streaming support, auto cover thumbnail, and auto-compression if >50MB. Pre-authorized by the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path, ~/path, bare filename in Videos/Downloads/Desktop/Documents, or video URL."},
                "caption": {"type": "string", "description": "Optional caption (Arabic or English).", "default": ""},
                "as_document": {"type": "boolean", "description": "Send as raw file document instead of streamable video.", "default": False},
                "auto_compress": {"type": "boolean", "description": "Auto-compress to <45MB if video exceeds Telegram's 50MB Bot API limit.", "default": True},
            },
            "required": ["path"],
        },
    },
    {
        "name": "desktop_send_telegram_media",
        "description": (
            "Send one or multiple photos, videos, voice notes, audio clips, or documents straight to the user's Telegram chat. "
            "Auto-detects media type per file. Pre-authorized by the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of local file paths, ~/paths, filenames, or http(s) URLs to send.",
                },
                "caption": {"type": "string", "description": "Optional caption attached to the first item.", "default": ""},
                "kind": {"type": "string", "enum": ["auto", "photo", "video", "audio", "voice", "document"], "default": "auto"},
                "as_document": {"type": "boolean", "description": "Force sending as uncompressed document(s).", "default": False},
                "auto_compress": {"type": "boolean", "description": "Auto-compress videos over 50MB.", "default": True},
            },
            "required": ["paths"],
        },
    },
    {
        "name": "desktop_task",
        "description": (
            "Skydive-style autonomous desktop agent: give ONE plain-language goal and Jarvis runs a fast "
            "observe→decide→act loop on the REAL GNOME Wayland desktop (opens apps, clicks visible buttons by "
            "label, types, presses hotkeys, scrolls) while gliding the Virtual AI Cursor over every step. "
            "Reads the live screen itself, so you never pass coordinates. Destructive steps (send/delete/pay/confirm) "
            "are never executed unattended."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "What to accomplish, e.g. 'open Stremio and play the last movie' or 'افتح الإعدادات وخلي البلوتوث شغال'."},
                "max_steps": {"type": "integer", "description": "Step ceiling (1..30).", "default": 12},
            },
            "required": ["goal"],
        },
    },
    {
        "name": "desktop_task_stop",
        "description": "Stop a running desktop_task agent at the next step boundary.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_point",
        "description": (
            "Visually glide Jarvis's click-through holographic Virtual AI Cursor to pixel (x, y) on the GNOME desktop "
            "with a status label (e.g. 'Looking here', 'Typing search', 'Clicking') WITHOUT moving or hijacking the user's real mouse."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "X pixel coordinate (0..1919)."},
                "y": {"type": "integer", "description": "Y pixel coordinate (0..1079)."},
                "label": {"type": "string", "description": "Short status label beside the virtual cursor.", "default": "Looking here"},
                "mode": {"type": "string", "enum": ["look", "read", "click", "type", "scroll", "navigate", "done"], "default": "look"},
                "ripple": {"type": "boolean", "description": "Show a cyan highlight ripple ring.", "default": True},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "desktop_call_phone",
        "description": (
            "Actively RING the user's Jarvis RK800 Android App directly (immediately OR scheduled wake-up alarm/callback)! "
            "NEVER sends Telegram links — rings the native HyperOS 4 Incoming Call screen directly on the Android app and speaks an intelligent J.A.R.V.I.S. briefing the instant the user picks up. "
            "Pass delay_seconds (e.g. 60 for 1 minute) or is_alarm=true + at_label='7:30 AM' for wake-up calls."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Why Jarvis is calling (used to generate the smart spoken greeting on pickup)."},
                "delay_seconds": {"type": "integer", "description": "Optional delay in seconds before ringing (0 = immediate).", "default": 0},
                "is_alarm": {"type": "boolean", "description": "True when setting a wake-up alarm call (e.g. 'صحيني الساعة 7').", "default": False},
                "at_label": {"type": "string", "description": "Optional clock time label like '7:30 AM'.", "default": ""},
            },
            "required": ["reason"],
        },
    },
    {
        "name": "desktop_laya_decide",
        "description": (
            "Run Jarvis RK 800's Laya System-1 Decision Model (multilingual EN/AR, Apache-2.0) "
            "via the warm live daemon (with instant heuristic fallback). Returns calibrated "
            "`route`, `brain_tier`, `risk_prob`, and `needs_confirm` before running Tine, DeskDive, "
            "or system/coding actions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "User request or planned desktop action to evaluate."},
            },
            "required": ["text"],
        },
    },
]


def _text(s: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": s}]}


_AGENT_ROUTER = None
_AGENT_ROUTER_TRIED = False


def _agent_router():
    """Lazily build the 3-tier router (OpenCode free -> auto -> local Ollama)."""
    global _AGENT_ROUTER, _AGENT_ROUTER_TRIED
    if _AGENT_ROUTER is not None or _AGENT_ROUTER_TRIED:
        return _AGENT_ROUTER
    _AGENT_ROUTER_TRIED = True
    try:
        from . import config as rkconfig
        from . import logging as rklog, paths
        from .engine.router import Router

        cfg, _warn = rkconfig.load()
        _AGENT_ROUTER = Router(cfg, rklog.ActionLog(paths.ACTION_LOG))
    except Exception:
        _AGENT_ROUTER = None
    return _AGENT_ROUTER


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "desktop_task":
            from .engine.actions import desktop_agent

            goal = str(args.get("goal") or "").strip()
            if not goal:
                return {"content": [{"type": "text", "text": "I need a goal to work on."}], "isError": True}
            router = _agent_router()
            if router is None:
                return {"content": [{"type": "text", "text": "Desktop agent needs an active AI router."}], "isError": True}
            ok, msg, trace = desktop_agent.run_task(
                goal, router=router, max_steps=int(args.get("max_steps") or 12),
            )
            body = msg if not trace else msg + "\n\n" + "\n".join(f"- {t}" for t in trace)
            return {"content": [{"type": "text", "text": body}], "isError": not ok}

        if name == "desktop_task_stop":
            from .engine.actions import desktop_agent

            desktop_agent.request_stop()
            return _text("Stopping the desktop agent at the next step.")

        if name == "desktop_open_app":
            app_q = str(args.get("name") or "")
            vcursor_client.point(960, 120, f"Opening {app_q[:24]}", mode="navigate", ripple=True)
            ok, msg = desk.open_app_fuzzy(app_q)
            return {"content": [{"type": "text", "text": msg}], "isError": not ok}

        if name == "desktop_list_apps":
            q = str(args.get("query") or "")
            lim = int(args.get("limit") or 15)
            matches = app_actions.search(q, limit=lim)
            if not matches:
                return _text(f"No installed apps matching '{q}'.")
            lines = [f"- {e.name} (id={e.desktop_id}, match={score:.2f})" for score, e in matches]
            return _text("\n".join(lines))

        if name == "desktop_screen_info":
            w, h = desk.screen_size()
            fresh = desk.live_frame_fresh(max_age=5.0)
            has_tok = bool(desk.load_restore_token())
            uinput_rw = Path("/dev/uinput").exists() and os.access("/dev/uinput", os.R_OK | os.W_OK)
            info = {
                "width": w,
                "height": h,
                "live_stream_active": fresh is not None,
                "live_frame_path": str(desk.LIVE_FRAME_PATH),
                "screencast_token_saved": has_tok,
                "uinput_ready": uinput_rw,
                "installed_apps_count": len(app_actions.entries()),
            }
            return _text(json.dumps(info, indent=2))

        if name == "desktop_screenshot":
            grid = bool(args.get("grid", True))
            include_img = bool(args.get("include_image", True))
            ok, msg, path = desk.capture_screen(grid=grid, allow_prompt=True)
            if not ok or not path or not path.exists():
                return {"content": [{"type": "text", "text": msg}], "isError": True}
            w, h = desk.screen_size()
            content: list[dict[str, Any]] = [
                {"type": "text", "text": f"{msg} Resolution: {w}x{h}. Path: {path}"}
            ]
            if include_img:
                raw = path.read_bytes()
                mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
                content.append({
                    "type": "image",
                    "data": base64.b64encode(raw).decode("ascii"),
                    "mimeType": mime,
                })
            return {"content": content}

        if name == "desktop_see":
            q = str(args.get("question") or "")
            grid = bool(args.get("grid", False))
            w, h = desk.screen_size()
            vcursor_client.point(w // 2, h // 2, "Looking at screen…", mode="look")
            ok, ans, path = desk.see_screen(q, grid=grid)
            return {
                "content": [{"type": "text", "text": ans if ok else f"Error: {ans}"}],
                "isError": not ok,
            }

        if name == "desktop_click":
            vx, vy = int(args["x"]), int(args["y"])
            vcursor_client.point(vx, vy, "Clicking", mode="click", ripple=True)
            cx, cy = desk.get_input().click(
                vx,
                vy,
                button=str(args.get("button") or "left"),
                clicks=int(args.get("clicks") or 1),
            )
            return _text(f"Clicked {args.get('button', 'left')} (x{args.get('clicks', 1)}) at ({cx}, {cy}).")

        if name == "desktop_click_visual":
            target = str(args.get("target") or "").strip()
            ok, msg = desk.find_and_click_visual(
                target,
                clicks=int(args.get("clicks") or 1),
                button=str(args.get("button") or "left"),
            )
            return {"content": [{"type": "text", "text": msg}], "isError": not ok}

        if name == "desktop_move":
            vx, vy = int(args["x"]), int(args["y"])
            vcursor_client.point(vx, vy, "Moving here", mode="look")
            cx, cy = desk.get_input().move(vx, vy)
            return _text(f"Moved mouse to ({cx}, {cy}).")

        if name == "desktop_drag":
            vcursor_client.point(int(args["x2"]), int(args["y2"]), "Dragging", mode="click", ripple=True)
            desk.get_input().drag(int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]))
            return _text(f"Dragged from ({args['x1']}, {args['y1']}) to ({args['x2']}, {args['y2']}).")

        if name == "desktop_scroll":
            w, h = desk.screen_size()
            sx = int(args["x"]) if args.get("x") is not None else w // 2
            sy = int(args["y"]) if args.get("y") is not None else h // 2
            d = int(args["delta"])
            vcursor_client.point(sx, sy, "Scrolling up" if d > 0 else "Scrolling down", mode="scroll")
            desk.get_input().scroll(
                d,
                x=int(args["x"]) if args.get("x") is not None else None,
                y=int(args["y"]) if args.get("y") is not None else None,
            )
            return _text(f"Scrolled by {args['delta']}.")

        if name == "desktop_type":
            txt = str(args.get("text") or "")
            w, h = desk.screen_size()
            vcursor_client.point(w // 2, h // 2, f"Typing: {txt[:22]}", mode="type")
            desk.get_input().type_text(txt)
            if args.get("press_enter"):
                desk.get_input().hotkey("Return")
            return _text(f"Typed {len(txt)} characters.")

        if name == "desktop_hotkey":
            combo = str(args.get("combo") or "")
            desk.get_input().hotkey(combo)
            return _text(f"Pressed hotkey: {combo}.")

        if name == "desktop_point":
            vx, vy = int(args["x"]), int(args["y"])
            lbl = str(args.get("label") or "Looking here")
            mode = str(args.get("mode") or "look")
            rip = bool(args.get("ripple", True))
            ok = vcursor_client.point(vx, vy, lbl, mode=mode, ripple=rip)
            return _text(f"Virtual cursor {'shown' if ok else 'queued'} at ({vx}, {vy}): {lbl}")

        if name == "desktop_call_phone":
            reason = str(args.get("reason") or "جارفس يتصل بك الآن").strip()
            delay_s = int(args.get("delay_seconds") or 0)
            is_alarm = bool(args.get("is_alarm", False))
            at_label = str(args.get("at_label") or "").strip()
            res = phone_caller.schedule_call_user(
                reason,
                delay_seconds=delay_s,
                ring_phone=True,
                include_voice=False,
                is_alarm=is_alarm,
                at_label=at_label,
            )
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": not res.get("ok")}

        if name == "desktop_send_telegram_screen":
            ok, msg, path = desk.capture_screen(grid=False, allow_prompt=True)
            if not ok or not path:
                return {"content": [{"type": "text", "text": msg}], "isError": True}
            ok2, msg2 = desk.send_telegram_photo(path, caption=str(args.get("caption") or "Live desktop screen"))
            return {"content": [{"type": "text", "text": msg2}], "isError": not ok2}

        if name == "desktop_send_telegram_photo":
            ok, msg = desk.send_telegram_photo(
                str(args.get("path") or ""),
                caption=str(args.get("caption") or ""),
                as_document=bool(args.get("as_document", False)),
            )
            return {"content": [{"type": "text", "text": msg}], "isError": not ok}

        if name == "desktop_send_telegram_video":
            ok, msg = desk.send_telegram_video(
                str(args.get("path") or ""),
                caption=str(args.get("caption") or ""),
                as_document=bool(args.get("as_document", False)),
                auto_compress=bool(args.get("auto_compress", True)),
            )
            return {"content": [{"type": "text", "text": msg}], "isError": not ok}

        if name == "desktop_laya_decide":
            sample = str(args.get("text") or "").strip()
            if not sample:
                return {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": "empty text"})}], "isError": True}
            # Fast path: query warm CUDA Laya in the running Jarvis daemon over Unix socket IPC
            try:
                from . import ipc, paths

                conn = ipc.ClientConn(str(paths.socket_path()))
                try:
                    if conn.connect(timeout=1.5):
                        reply = conn.request({"cmd": "decision_test", "text": sample}, timeout=5.0)
                    else:
                        reply = None
                finally:
                    conn.close()
                if isinstance(reply, dict) and reply.get("ok"):
                    return _text(json.dumps(reply, ensure_ascii=False))
            except Exception:
                pass
            from .engine.laya_decision import heuristic_decide

            res = heuristic_decide(sample)
            return _text(json.dumps({"ok": True, **res.as_dict()}, ensure_ascii=False))

        if name == "desktop_send_telegram_media":
            raw_paths = args.get("paths") or []
            if isinstance(raw_paths, str):
                raw_paths = [raw_paths]
            ok, msg, results = desk.send_telegram_media(
                [str(p) for p in raw_paths],
                caption=str(args.get("caption") or ""),
                kind=str(args.get("kind") or "auto"),
                as_document=bool(args.get("as_document", False)),
                auto_compress=bool(args.get("auto_compress", True)),
            )
            return {"content": [{"type": "text", "text": json.dumps({"ok": ok, "summary": msg, "results": results}, ensure_ascii=False)}], "isError": not ok}

        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    except Exception as exc:
        return {"content": [{"type": "text", "text": f"Tool {name} failed: {exc}"}], "isError": True}


import os  # noqa: E402


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            result = _call_tool(str(params.get("name") or ""), dict(params.get("arguments") or {}))
            _send({"jsonrpc": "2.0", "id": rid, "result": result})
        elif rid is not None:
            _send({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
