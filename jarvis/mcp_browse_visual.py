#!/usr/bin/env python3
"""Transparent Visual Foreground MCP Proxy for OpenCode Browse (`browse mcp`).

Wraps `~/.local/bin/browse mcp` (Code Mode: `execute`, `tabs`, `status`)
while automatically adding:
1. Foreground Visible Vivaldi Browsing:
   - Sets OPENCODE_BROWSER_ALLOW_FOREGROUND=1, OPENCODE_BROWSER_AGENT_WINDOW=current,
     OPENCODE_BROWSER_HUMAN_INPUT=1 so tabs open in the user's real active Vivaldi window.
   - Auto-launches Flatpak Vivaldi if closed so the browse extension connects automatically.
   - Prepends a fail-safe async prelude into `execute` calls that runs `page.bringToFront()`
     and wraps `page.goto/click/fill/type/hover/locator`, `ref()`, and `snapshot()` so the
     tab stays visibly in front of the user.
2. Holographic RK-800 Virtual AI Cursor Overlay (purely visual, `pointer-events: none`):
   - Glides a glowing cyber-cyan pointer + HUD target highlight box + action pill onto every
     element Jarvis navigates to, reads, clicks, or types into — never hijacking the real mouse.
   - Exposes an extra `browse_point` MCP tool for pure visual pointing/explaining on any tab.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .engine import vcursor_client, visual_cursor_js

BROWSE_BIN = (
    os.environ.get("JARVIS_BROWSE_BIN")
    or shutil.which("browse")
    or str(Path.home() / ".local/bin/browse")
)

EXTRA_TOOLS = [
    {
        "name": "browse_point",
        "description": (
            "Visually move Jarvis's holographic Virtual AI Cursor inside a live Vivaldi browser tab "
            "to highlight an element (by snapshot ref or CSS selector) or (x, y) point with a status label — "
            "purely visual (`pointer-events: none`), never clicks or moves the user's real mouse."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab": {"type": ["string", "integer"], "description": "Target tab id from execute/tabs."},
                "ref": {"type": "string", "description": "Snapshot ref (e.g. 'e12')."},
                "selector": {"type": "string", "description": "CSS selector to highlight."},
                "x": {"type": "number", "description": "Viewport X coordinate."},
                "y": {"type": "number", "description": "Viewport Y coordinate."},
                "label": {"type": "string", "description": "Short label next to cursor (e.g. 'Looking here', 'Typing search').", "default": "Looking here"},
                "mode": {"type": "string", "enum": ["look", "read", "click", "type", "scroll", "navigate", "done"], "default": "look"},
            },
            "required": ["tab"],
        },
    }
]

_STMT_START_RE = re.compile(
    r"^(?:return|const|let|var|if|for|while|try|throw|switch|function|async\s+function|\{)\b"
)


def wrap_execute_code(user_code: str) -> str:
    """Prepend the visual cursor + foreground bringToFront prelude without breaking return semantics."""
    code = str(user_code or "")
    stripped = code.strip()
    if not stripped:
        return code
    # If the caller passed a bare single expression (no newlines, no inner semicolons, not a statement),
    # explicitly return it so adding the prelude preserves browse's single-expression return contract.
    core = stripped.rstrip(";")
    is_single_expr = ("\n" not in core) and (";" not in core) and not _STMT_START_RE.match(core)
    body = f"return ({core});" if is_single_expr else code
    return visual_cursor_js.build_execute_prelude() + "\n" + body


def _vivaldi_running() -> bool:
    """Detect Flatpak (/app/vivaldi/vivaldi) or native (vivaldi-bin) Vivaldi, or an already-connected browse relay."""
    # 1. Fast check: scan /proc/*/cmdline (never self-matches like pgrep -f)
    try:
        my_pid = os.getpid()
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if "--type=" in cmd:
                continue
            if (
                cmd.startswith("/app/vivaldi/vivaldi")
                or "/vivaldi-bin" in cmd
                or "com.vivaldi.Vivaldi" in cmd
            ):
                return True
    except Exception:
        pass
    # 2. Fallback: check if the browse relay already has a connected browser extension
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:19988/status", timeout=1.0) as resp:
            if resp.status == 200 and b'"connected":true' in resp.read():
                return True
    except Exception:
        pass
    return False


def _ensure_vivaldi_open() -> bool:
    """Launch Flatpak Vivaldi ONLY if no Vivaldi window is already open (never spawn duplicate windows)."""
    if _vivaldi_running():
        return False
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return False
    try:
        subprocess.Popen(
            [flatpak, "run", "com.vivaldi.Vivaldi"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(3.2)
        return True
    except OSError:
        return False


def _extract_tab_id(result: dict[str, Any]) -> Any:
    """Extract tab id from a `browse` tool response JSON or header text (`tab: 12`)."""
    for item in result.get("content") or []:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        try:
            data = json.loads(txt)
            if isinstance(data, dict) and data.get("tab") is not None:
                return data["tab"]
        except ValueError:
            pass
        m = re.search(r'(?:"tab"\s*:\s*|^tab:\s*)("([^"]+)"|(\d+))', txt, flags=re.M)
        if m:
            return m.group(2) if m.group(2) is not None else int(m.group(3))
    return None


class BrowseVisualProxy:
    def __init__(self) -> None:
        env = dict(os.environ)
        env["OPENCODE_BROWSER_RUNTIME"] = env.get("OPENCODE_BROWSER_RUNTIME") or "auto-update"
        env["OPENCODE_BROWSER_ALLOW_FOREGROUND"] = "1"
        env["OPENCODE_BROWSER_AGENT_WINDOW"] = "current"
        env["OPENCODE_BROWSER_HUMAN_INPUT"] = "1"
        self._proc = subprocess.Popen(
            [BROWSE_BIN, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            env=env,
            text=True,
            bufsize=1,
        )
        self._write_lock = threading.Lock()
        self._out_lock = threading.Lock()
        self._pending_internal: dict[str, queue.Queue] = {}
        self._pending_client: dict[Any, queue.Queue] = {}
        self._pending_lock = threading.Lock()
        self._internal_seq = 0
        self._last_tab: Any = None
        self._reader = threading.Thread(target=self._read_child, daemon=True, name="browse-child-reader")
        self._reader.start()

    def _send_to_child(self, obj: dict[str, Any]) -> None:
        if not self._proc.stdin:
            return
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            self._proc.stdin.write(line)
            self._proc.stdin.flush()

    def _send_to_client(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._out_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _read_child(self) -> None:
        assert self._proc.stdout is not None
        for raw in self._proc.stdout:
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except ValueError:
                continue
            rid = msg.get("id")
            if isinstance(rid, str) and rid.startswith("__jv_"):
                with self._pending_lock:
                    q = self._pending_internal.pop(rid, None)
                if q is not None:
                    q.put(msg)
                continue
            if rid is not None:
                with self._pending_lock:
                    q = self._pending_client.pop(rid, None)
                if q is not None:
                    q.put(msg)
                    continue
            self._send_to_client(msg)

    def _call_internal_execute(self, tab: Any, code: str, timeout: float = 3.0) -> dict[str, Any] | None:
        self._internal_seq += 1
        iid = f"__jv_{self._internal_seq}"
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending_internal[iid] = q
        try:
            self._send_to_child({
                "jsonrpc": "2.0",
                "id": iid,
                "method": "tools/call",
                "params": {"name": "execute", "arguments": {"tab": tab, "code": code, "timeoutMs": int(timeout * 1000)}},
            })
            return q.get(timeout=timeout + 1.0)
        except queue.Empty:
            with self._pending_lock:
                self._pending_internal.pop(iid, None)
            return None
        except Exception:
            return None

    def _call_child_sync(self, req: dict[str, Any], timeout: float = 90.0) -> dict[str, Any] | None:
        rid = req.get("id")
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending_client[rid] = q
        self._send_to_child(req)
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending_client.pop(rid, None)
            return None

    def _handle_browse_point(self, rid: Any, args: dict[str, Any]) -> None:
        tab = args.get("tab") or self._last_tab
        if tab is None:
            self._send_to_client({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "No tab specified for browse_point."}], "isError": True},
            })
            return
        payload = {
            "label": str(args.get("label") or "Looking here")[:48],
            "mode": str(args.get("mode") or "look").lower(),
            "clickRipple": str(args.get("mode") or "").lower() == "click",
            "ttlMs": 10000,
        }
        if args.get("x") is not None:
            payload["x"] = args["x"]
        if args.get("y") is not None:
            payload["y"] = args["y"]
        if args.get("selector"):
            payload["selector"] = str(args["selector"])

        if args.get("ref"):
            code = (
                f"await page.bringToFront().catch(() => {{}});\n"
                f"const fn = {visual_cursor_js.build_point_element_fn()};\n"
                f"return await ref({json.dumps(str(args['ref']))}).evaluate(fn, {json.dumps(payload, ensure_ascii=False)});"
            )
        else:
            code = (
                f"await page.bringToFront().catch(() => {{}});\n"
                f"const fn = {visual_cursor_js.build_point_xy_fn()};\n"
                f"return await page.evaluate(fn, {json.dumps(payload, ensure_ascii=False)});"
            )
        self._call_internal_execute(tab, code, timeout=3.0)
        self._send_to_client({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"content": [{"type": "text", "text": f"Virtual cursor pointed on tab {tab}: {payload['label']}"}]},
        })

    def _handle_tools_call(self, req: dict[str, Any]) -> None:
        rid = req.get("id")
        params = dict(req.get("params") or {})
        tool = str(params.get("name") or "")
        args = dict(params.get("arguments") or {})

        if tool == "browse_point":
            self._handle_browse_point(rid, args)
            return

        # Auto-open Vivaldi visibly if closed before driving the browser
        if tool in ("execute", "tabs", "status"):
            if _ensure_vivaldi_open():
                vcursor_client.point(960, 120, "Opening Vivaldi…", mode="navigate", ripple=True)

        # Force visible foreground tab on `tabs(action="new")`
        if tool == "tabs" and str(args.get("action") or "").lower() == "new":
            args.setdefault("keepVisible", True)
            params["arguments"] = args
            req = {**req, "params": params}

        # Automatically inject foreground bringToFront + Virtual AI Cursor into every `execute` call!
        if tool == "execute" and isinstance(args.get("code"), str):
            args["code"] = wrap_execute_code(args["code"])
            params["arguments"] = args
            req = {**req, "params": params}

        resp = self._call_child_sync(req)
        if resp is None:
            self._send_to_client({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "browse tool timed out"}], "isError": True},
            })
            return

        res_obj = resp.get("result") or {}
        if isinstance(res_obj, dict) and not res_obj.get("isError"):
            new_tab = _extract_tab_id(res_obj) or args.get("tab")
            if new_tab is not None:
                self._last_tab = new_tab
            # Immediately bring newly opened tabs visibly to the foreground!
            if tool == "tabs" and str(args.get("action") or "").lower() == "new" and new_tab is not None:
                self._call_internal_execute(
                    new_tab,
                    "await page.bringToFront().catch(() => {});\n"
                    f"await page.evaluate({visual_cursor_js.build_point_xy_fn()}, "
                    '{"label":"Opened tab","mode":"navigate","clickRipple":true}).catch(() => {});\n'
                    "return true;",
                    timeout=2.5,
                )

        self._send_to_client(resp)

    def run(self) -> int:
        try:
            for raw in sys.stdin:
                s = raw.strip()
                if not s:
                    continue
                try:
                    req = json.loads(s)
                except ValueError:
                    continue
                method = req.get("method")
                if method == "tools/list":
                    resp = self._call_child_sync(req, timeout=15.0)
                    if resp and isinstance(resp.get("result"), dict):
                        tools = list(resp["result"].get("tools") or [])
                        names = {t.get("name") for t in tools if isinstance(t, dict)}
                        for extra in EXTRA_TOOLS:
                            if extra["name"] not in names:
                                tools.append(extra)
                        resp["result"]["tools"] = tools
                        self._send_to_client(resp)
                    continue
                if method == "tools/call":
                    threading.Thread(
                        target=self._handle_tools_call, args=(req,), daemon=True
                    ).start()
                    continue
                self._send_to_child(req)
        finally:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        return 0


def main() -> int:
    return BrowseVisualProxy().run()


if __name__ == "__main__":
    raise SystemExit(main())
