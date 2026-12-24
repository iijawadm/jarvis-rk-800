"""Safe tool registry for local Ollama tool-calling models.

Exposes Jarvis's real, verified desktop & browser DevTools actions in OpenAI/Ollama
JSON-schema tool format so ANY local Ollama model with tool support (e.g. qwen3-vl,
qwen3, qwen2.5, llama3.2, hermes3, gemma4) can control Vivaldi via CDP, launch apps,
check system metrics, adjust volume, search files, set timers, and generate images.

Every tool returns a concise, honest string result; high-risk tools remain gated.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from .actions import apps, browser, desktop, files, images, system

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "browser_tabs",
            "description": "List currently open tabs in the Vivaldi browser via Chrome DevTools.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_open",
            "description": "Open a URL in Vivaldi browser via Chrome DevTools.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full URL or domain, e.g. https://wikipedia.org"},
                    "new_tab": {"type": "boolean", "description": "Open in a new tab (default true)."},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_read_page",
            "description": "Read the title, URL, and visible text of the active Vivaldi browser tab.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": "Click a button, link, or element by visible text or CSS selector in the active Vivaldi tab.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Visible text or CSS selector to click"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_type",
            "description": "Type text into a search box or input field in the active Vivaldi tab.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type"},
                    "selector": {"type": "string", "description": "Optional CSS selector"},
                    "submit": {"type": "boolean", "description": "Submit the form / press Enter after typing"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_scroll",
            "description": "Scroll the active Vivaldi browser page up (negative delta_y) or down (positive delta_y).",
            "parameters": {
                "type": "object",
                "properties": {
                    "delta_y": {"type": "integer", "description": "Pixels to scroll (e.g. 500 down, -500 up)"},
                },
                "required": ["delta_y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_elements",
            "description": "Get numbered interactive elements (links, buttons, inputs with coordinates) from the active Vivaldi tab.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_time_and_date",
            "description": "Get the current local system time and date.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sysinfo",
            "description": "Get live CPU, RAM, disk, and GPU usage of this Linux machine.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Launch an installed Linux desktop application by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "Application name, e.g. vivaldi, calculator, files"},
                },
                "required": ["app"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": "Set system speaker volume percentage (0 to 150) or mute/unmute.",
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {"type": "integer", "description": "Volume percent 0-150"},
                    "mute": {"type": "boolean", "description": "Set true to mute or false to unmute"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search for files by filename in Documents, Downloads, and Desktop.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Filename search term"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "Generate an image from a text prompt (uses free online API with local SD-Turbo fallback) and save it to Pictures/Jarvis.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Vivid description of the image to generate"},
                    "prefer_local": {"type": "boolean", "description": "Set true to force local offline model"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_telegram_photo",
            "description": "Send a local image/picture or image URL directly to the user's Telegram chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, filename, or URL of the photo to send"},
                    "caption": {"type": "string", "description": "Optional caption"},
                    "as_document": {"type": "boolean", "description": "Send uncompressed original as document"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_telegram_video",
            "description": "Send a local video file (MP4/MOV/MKV/WEBM) or video URL directly to the user's Telegram chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, filename, or URL of the video to send"},
                    "caption": {"type": "string", "description": "Optional caption"},
                    "as_document": {"type": "boolean", "description": "Send as raw file document"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_telegram_media",
            "description": "Send one or more photos, videos, audio clips, or files to the user's Telegram chat (auto-detects type).",
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "items": {"type": "string"}, "description": "List of file paths or URLs"},
                    "caption": {"type": "string", "description": "Optional caption"},
                },
                "required": ["paths"],
            },
        },
    },
]


class ToolExecutor:
    """Executes registered Jarvis tools safely for local LLM tool-calls."""

    def __init__(self, *, on_image: Callable[[str, str], None] | None = None, log=None):
        self.on_image = on_image
        self.log = log

    def execute(self, name: str, args: dict[str, Any] | None = None) -> str:
        args = args if isinstance(args, dict) else {}
        try:
            ok, msg = self._dispatch(name, args)
        except Exception as exc:
            ok, msg = False, f"Tool {name} failed: {type(exc).__name__}: {exc}"

        if self.log:
            self.log.write(
                f"tool_{name}",
                category="tool",
                params={k: str(v)[:120] for k, v in args.items()},
                result="ok" if ok else "fail",
                error=None if ok else msg[:300],
                source="local_tool",
            )
        return msg

    def _dispatch(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        if name == "browser_tabs":
            ok, msg, _tabs = browser.list_tabs()
            return ok, msg
        if name == "browser_open":
            return browser.open_url(str(args.get("url") or ""), new_tab=bool(args.get("new_tab", True)))
        if name == "browser_read_page":
            return browser.read_page()
        if name == "browser_click":
            return browser.click_text(str(args.get("target") or ""))
        if name == "browser_type":
            return browser.type_text(
                str(args.get("text") or ""),
                selector=str(args.get("selector") or ""),
                submit=bool(args.get("submit", False)),
            )
        if name == "browser_scroll":
            return browser.scroll(int(args.get("delta_y") or 500))
        if name == "browser_elements":
            ok, snap = browser.accessibility_snapshot(max_items=25)
            if not ok:
                return False, str(snap.get("error") or "failed")
            els = snap.get("elements") or []
            lines = [f"[{e['idx']}] <{e['tag']}> {e['label']!r} ({e['x']},{e['y']})" for e in els[:20]]
            return True, f"URL: {snap.get('url')} | Elements: " + "; ".join(lines)
        if name == "get_time_and_date":
            return True, time.strftime("%A, %d %B %Y, %I:%M %p")
        if name == "get_sysinfo":
            ok, msg, _data = system.sysinfo()
            return ok, msg
        if name == "open_app":
            ok, msg, _entry = apps.launch(str(args.get("app") or ""))
            return ok, msg
        if name == "set_volume":
            if "mute" in args and args["mute"] is not None:
                return system.volume_mute(bool(args["mute"]))
            if "level" in args and args["level"] is not None:
                return system.volume_set(int(args["level"]))
            return system.volume_get()
        if name == "search_files":
            ok, msg, _hits = files.search(str(args.get("query") or ""))
            return ok, msg
        if name == "generate_image":
            prompt = str(args.get("prompt") or "")
            prefer_local = bool(args.get("prefer_local", False))
            ok, msg, saved_path, final_prompt = images.generate(
                prompt,
                router=None,
                prefer_local=prefer_local,
                open_viewer=True,
            )
            if ok and saved_path is not None and self.on_image:
                try:
                    self.on_image(str(saved_path), final_prompt)
                except Exception:
                    pass
            return ok, msg
        if name == "send_telegram_photo":
            return desktop.send_telegram_photo(
                str(args.get("path") or ""),
                caption=str(args.get("caption") or ""),
                as_document=bool(args.get("as_document", False)),
            )
        if name == "send_telegram_video":
            return desktop.send_telegram_video(
                str(args.get("path") or ""),
                caption=str(args.get("caption") or ""),
                as_document=bool(args.get("as_document", False)),
            )
        if name == "send_telegram_media":
            raw_paths = args.get("paths") or []
            if isinstance(raw_paths, str):
                raw_paths = [raw_paths]
            ok, msg, _res = desktop.send_telegram_media(
                [str(p) for p in raw_paths],
                caption=str(args.get("caption") or ""),
            )
            return ok, msg
        return False, f"Unknown tool: {name}"
