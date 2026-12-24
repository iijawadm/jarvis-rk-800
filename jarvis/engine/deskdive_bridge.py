"""Ultra-fast desktop control & Live Vision bridge for Jarvis RK 800.

Supports two switchable GNOME Wayland engines configured by `app.desktop_engine`:
- **Tine** (`"tine"`, default when installed): zero-popup GNOME Wayland screenshots
  (`tine screenshot`), glowing visual AI cursor + uinput via `tine inputd`
  (`tine click`, `tine type`, `tine key`, `tine focus`, `tine windows`).
- **DeskDive** (`"deskdive"`): persistent warm `deskdive mcp` process (`DESKDIVE_NO_HUD=1`),
  ~30ms GNOME Wayland PipeWire captures + native `/dev/uinput` mouse/keyboard injection.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .. import paths
from . import desktop_engines
from .mediator import strip_thinking

DESKDIVE_BIN = Path.home() / ".local/bin/deskdive"
DESKDIVE_CFG = Path.home() / ".config/deskdive/deskdive.toml"
TINE_BIN = Path.home() / ".local/bin/tine"
_JSON_RE = re.compile(r"\{[\s\S]*\}")

_QUICK_SITES = {
    "youtube": "https://www.youtube.com",
    "يوتيوب": "https://www.youtube.com",
    "vivaldi": "about:blank",
    "فيفالدي": "about:blank",
    "google": "https://www.google.com",
    "جوجل": "https://www.google.com",
    "github": "https://github.com",
    "facebook": "https://www.facebook.com",
    "marketplace": "https://www.facebook.com/marketplace",
    "technical city": "https://technical.city",
}

_TINE_KEY_MAP = {
    "control_l": "ctrl",
    "control_r": "ctrl",
    "control": "ctrl",
    "alt_l": "alt",
    "alt_r": "alt",
    "shift_l": "shift",
    "shift_r": "shift",
    "super_l": "super",
    "super_r": "super",
    "meta_l": "super",
    "enter": "Return",
    "esc": "Escape",
}


def _png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """Read PNG (width, height) from IHDR header with zero external deps."""
    if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        try:
            w, h = struct.unpack(">II", png_bytes[16:24])
            if w > 0 and h > 0:
                return int(w), int(h)
        except Exception:
            pass
    return 1920, 1080


def _resize_png_if_needed(png_bytes: bytes, max_size: tuple[int, int] | None) -> bytes:
    if max_size is None:
        return png_bytes
    try:
        import io
        from PIL import Image

        im = Image.open(io.BytesIO(png_bytes))
        if im.width <= max_size[0] and im.height <= max_size[1]:
            return png_bytes
        im.thumbnail((int(max_size[0]), int(max_size[1])))
        buf = io.BytesIO()
        im.save(buf, format="PNG", compress_level=1)
        return buf.getvalue()
    except Exception:
        return png_bytes


def _normalize_xy(x: float, y: float, img_w: int = 960, img_h: int = 540) -> tuple[float, float]:
    """Convert either normalized [0..1] floats OR image pixel coords into [0..1]."""
    fx, fy = float(x), float(y)
    if 0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0:
        return fx, fy
    if fx <= img_w and fy <= img_h:
        return max(0.0, min(1.0, fx / float(img_w))), max(0.0, min(1.0, fy / float(img_h)))
    if fx <= 1000.0 and fy <= 1000.0:
        return max(0.0, min(1.0, fx / 1000.0)), max(0.0, min(1.0, fy / 1000.0))
    return max(0.0, min(1.0, fx / 1920.0)), max(0.0, min(1.0, fy / 1080.0))


def _compress_for_vision(png_bytes: bytes) -> tuple[str, str, int, int]:
    """Shrink PNG (~550KB) -> crisp 960x540 JPEG (~45KB) fast (optimize=False)."""
    try:
        import io
        from PIL import Image

        im = Image.open(io.BytesIO(png_bytes))
        if im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((960, 540), Image.Resampling.BILINEAR)
        w, h = im.size
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=72, optimize=False)
        return "image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii"), w, h
    except Exception:
        w, h = _png_dimensions(png_bytes)
        return "image/png", base64.b64encode(png_bytes).decode("ascii"), w, h


def _tine_sock_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "tine-input.sock")


def _tine_key_norm(k: str) -> str:
    raw = str(k).strip()
    return _TINE_KEY_MAP.get(raw.lower(), raw.lower())


def _deskdive_env() -> dict[str, str]:
    env = desktop_engines._desktop_env()
    env["DESKDIVE_NO_HUD"] = "1"
    env["DESKDIVE_JARVIS_UI"] = "1"
    return env


def _free_llm_key() -> str:
    try:
        data = json.loads((Path.home() / ".free-llm/config.json").read_text(encoding="utf-8"))
        return str(data.get("api_key") or "").strip()
    except Exception:
        return ""


class DeskDiveLiveClient:
    """Thread-safe Live Vision & desktop action client supporting both Tine and DeskDive."""

    def __init__(self, engine: str | None = None) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._task_cancel = threading.Event()
        self._req_id = 0
        self._forced_engine: str | None = (
            engine.lower() if engine and engine.lower() in desktop_engines.VALID_ENGINES else None
        )
        self._cached_engine: str = self._forced_engine or desktop_engines.get_active_engine()
        self._cfg_mtime: float = self._read_cfg_mtime()
        self._screen_size: tuple[int, int] = (1920, 1080)
        self._focused_win_cache: str = ""
        self._focused_win_ts: float = 0.0
        self._tine_inputd_warmed: bool = False
        self._gio_bus: Any = None
        self._tine_backend: str | None = None  # 'winrects' | 'ocr'
        self._last_envelope: dict[str, Any] | None = None

    @staticmethod
    def _read_cfg_mtime() -> float:
        try:
            return paths.CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0.0

    def active_engine(self) -> str:
        """Return currently active desktop engine ('tine' or 'deskdive'), auto-tracking config."""
        if self._forced_engine:
            return self._forced_engine
        mt = self._read_cfg_mtime()
        if mt != self._cfg_mtime:
            self._cfg_mtime = mt
            new_eng = desktop_engines.get_active_engine()
            if new_eng != self._cached_engine:
                self._cached_engine = new_eng
                if new_eng == "tine":
                    with self._lock:
                        self._close_mcp_locked()
        return self._cached_engine

    def engine_label(self) -> str:
        return "Tine" if self.active_engine() == "tine" else "DeskDive"

    def set_engine(self, engine: str | None) -> None:
        if engine is None:
            self._forced_engine = None
            self._cfg_mtime = -1.0
            self.active_engine()
            return
        eng = str(engine).strip().lower()
        if eng not in desktop_engines.VALID_ENGINES:
            return
        self._cached_engine = eng
        self._cfg_mtime = self._read_cfg_mtime()
        if eng == "tine":
            with self._lock:
                self._close_mcp_locked()

    def available(self) -> bool:
        if self.active_engine() == "tine":
            return desktop_engines._resolve_tine_bin() is not None
        return desktop_engines._resolve_deskdive_bin() is not None

    # ------------------------------------------------------------------
    # Tine backend (zero-subprocess Gio D-Bus + warm inputd socket)
    # ------------------------------------------------------------------
    def _tine_bin(self) -> str:
        b = desktop_engines._resolve_tine_bin()
        if b is None:
            raise RuntimeError("Tine binary not found at ~/.local/bin/tine")
        return str(b)

    def _get_gio_bus(self) -> Any:
        if self._gio_bus is not None:
            return self._gio_bus
        try:
            from gi.repository import Gio

            self._gio_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            return self._gio_bus
        except Exception:
            return None

    def _gio_dbus_call(self, path: str, iface: str, method: str, sig: str | None = None, args: tuple = ()) -> Any:
        bus = self._get_gio_bus()
        if bus is None:
            raise RuntimeError("Gio D-Bus unavailable")
        from gi.repository import Gio, GLib

        params = GLib.Variant(sig, args) if sig else None
        res = bus.call_sync(
            "org.gnome.Shell",
            path,
            iface,
            method,
            params,
            None,
            Gio.DBusCallFlags.NONE,
            6000,
            None,
        )
        unpacked = res.unpack()
        return unpacked[0] if len(unpacked) == 1 else unpacked

    def _tine_send_inputd(self, cmd: dict[str, Any], *, timeout: float = 4.0) -> dict[str, Any] | None:
        """Send a JSON-line command straight to tine-inputd Unix socket (<1ms overhead)."""
        sp = _tine_sock_path()
        if not os.path.exists(sp):
            return None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(sp)
            sock.sendall(json.dumps(cmd).encode("utf-8") + b"\n")
            data = b""
            while b"\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            if not data.strip():
                return None
            return json.loads(data.strip())
        except (OSError, json.JSONDecodeError):
            return None
        finally:
            sock.close()

    def _ensure_tine_inputd(self) -> None:
        if self._tine_inputd_warmed and os.path.exists(_tine_sock_path()):
            return
        if os.path.exists(_tine_sock_path()):
            resp = self._tine_send_inputd({"action": "ping"}, timeout=0.6)
            if resp and resp.get("ok"):
                self._tine_inputd_warmed = True
                return
        desktop_engines.ensure_tine_inputd(timeout=4.0)
        self._tine_inputd_warmed = True

    def _tine_list_windows_fast(self) -> list[dict[str, Any]] | None:
        try:
            raw = self._gio_dbus_call("/org/cua/WinRects", "org.cua.WinRects", "GetRects")
            if isinstance(raw, str):
                data = json.loads(raw)
                if isinstance(data, list):
                    self._tine_backend = "winrects"
                    return data
        except Exception:
            pass
        try:
            raw = self._gio_dbus_call("/org/gnome/OCRScreenshot", "org.gnome.OCRScreenshot", "ListWindows")
            if isinstance(raw, str):
                data = json.loads(raw)
                if isinstance(data, list):
                    self._tine_backend = "ocr"
                    return data
        except Exception:
            pass
        return None

    def _tine_focused_window(self) -> str:
        now = time.monotonic()
        if now - self._focused_win_ts < 1.5:
            return self._focused_win_cache
        self._focused_win_ts = now
        wins = self._tine_list_windows_fast()
        if wins is not None:
            for w in wins:
                if isinstance(w, dict) and w.get("focused"):
                    title = str(w.get("title") or "").strip()
                    self._focused_win_cache = title
                    return title
            return self._focused_win_cache
        try:
            p = subprocess.run(
                [self._tine_bin(), "windows"],
                capture_output=True,
                text=True,
                timeout=2.0,
                env=desktop_engines._desktop_env(),
            )
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    if "(focused)" in line:
                        title = line.split("[", 1)[0].strip()
                        self._focused_win_cache = title
                        return title
        except Exception:
            pass
        return self._focused_win_cache

    def _tine_capture_png_fast(self) -> bytes | None:
        if self._tine_backend in (None, "winrects"):
            try:
                b64_png = self._gio_dbus_call("/org/cua/WinRects", "org.cua.WinRects", "Capture")
                if isinstance(b64_png, str) and b64_png:
                    self._tine_backend = "winrects"
                    return base64.b64decode(b64_png)
            except Exception:
                if self._tine_backend == "winrects":
                    self._tine_backend = None
        return None

    def _observe_tine(self, max_size: tuple[int, int] | None = (1280, 720)) -> dict[str, Any]:
        t0 = time.perf_counter()
        raw_png = self._tine_capture_png_fast()
        if raw_png is None:
            tine_bin = self._tine_bin()
            tmp_path = os.path.join(tempfile.gettempdir(), f"jarvis_tine_live_{os.getpid()}.png")
            p = subprocess.run(
                [tine_bin, "screenshot", "-o", tmp_path],
                capture_output=True,
                text=True,
                timeout=8.0,
                env=desktop_engines._desktop_env(),
            )
            if p.returncode != 0 or not os.path.isfile(tmp_path):
                err = (p.stderr or p.stdout or "tine screenshot failed").strip()
                raise RuntimeError(err[:160])
            raw_png = Path(tmp_path).read_bytes()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        full_w, full_h = _png_dimensions(raw_png)
        self._screen_size = (full_w, full_h)
        out_png = _resize_png_if_needed(raw_png, max_size)
        win = self._tine_focused_window()
        return {
            "png": out_png,
            "dt_ms": dt_ms,
            "width": full_w,
            "height": full_h,
            "window": win,
            "envelope": None,
            "engine": "tine",
        }

    def _tine_action_to_inputd(self, action: dict[str, Any]) -> dict[str, Any] | None:
        if "move" in action:
            mv = action["move"] or {}
            pt = ((mv.get("target") or {}).get("point")) or {}
            sw, sh = self._screen_size
            px = max(1, min(sw - 1, int(round(float(pt.get("x", 0.5)) * sw))))
            py = max(1, min(sh - 1, int(round(float(pt.get("y", 0.5)) * sh))))
            return {"action": "move", "x": px, "y": py}
        if "click" in action:
            clk = action["click"] or {}
            pt = ((clk.get("target") or {}).get("point")) or {}
            nx = max(0.0, min(1.0, float(pt.get("x", 0.5))))
            ny = max(0.0, min(1.0, float(pt.get("y", 0.5))))
            sw, sh = self._screen_size
            px = max(1, min(sw - 1, int(round(nx * sw))))
            py = max(1, min(sh - 1, int(round(ny * sh))))
            button = str(clk.get("button") or "left").lower()
            if button not in ("left", "right", "middle"):
                button = "left"
            count = int(clk.get("count") or 1)
            return {"action": "click", "x": px, "y": py, "button": button, "double": count >= 2}
        if "text" in action:
            return {"action": "type", "text": str(action.get("text") or ""), "delay_ms": 2}
        if "key" in action:
            chord = (action["key"] or {}).get("chord") or ["return"]
            if isinstance(chord, str):
                chord = [chord]
            mapped = [_tine_key_norm(k) for k in chord if str(k).strip()]
            return {"action": "key", "combo": "+".join(mapped) or "return"}
        if "scroll" in action:
            delta = int((action["scroll"] or {}).get("delta", -3))
            key_name = "pagedown" if delta < 0 else "pageup"
            if abs(delta) <= 2:
                key_name = "down" if delta < 0 else "up"
            return {"action": "key", "combo": key_name}
        return None

    def _act_tine(self, action: dict[str, Any]) -> dict[str, Any]:
        # Fast in-process focus via Gio D-Bus (<3ms vs 250ms CLI)
        if "focus" in action:
            app = str(action["focus"] or "").strip()
            if not app:
                raise RuntimeError("Empty window name for tine focus")
            wins = self._tine_list_windows_fast()
            if wins is not None and self._tine_backend == "winrects":
                q = app.lower()
                for w in wins:
                    if not isinstance(w, dict):
                        continue
                    if q in str(w.get("title") or "").lower() or q in str(w.get("wm_class") or "").lower():
                        ok = self._gio_dbus_call(
                            "/org/cua/WinRects", "org.cua.WinRects", "Activate", "(u)", (int(w["id"]),)
                        )
                        if ok:
                            self._focused_win_ts = 0.0
                            return {"ok": True, "engine": "tine", "output": f"Focused {w.get('title')}"}
            tine_bin = self._tine_bin()
            p = subprocess.run(
                [tine_bin, "focus", app],
                capture_output=True, text=True, timeout=6.0, env=desktop_engines._desktop_env(),
            )
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine focus failed").strip()[:160])
            self._focused_win_ts = 0.0
            return {"ok": True, "engine": "tine", "output": p.stdout.strip()}

        # Fast direct Unix socket round-trip to warm tine-inputd (<1ms IPC!)
        self._ensure_tine_inputd()
        if "batch" in action and isinstance(action["batch"], list):
            steps = [s for a in action["batch"] if (s := self._tine_action_to_inputd(a)) is not None]
            if steps:
                resp = self._tine_send_inputd({"action": "batch", "steps": steps})
                if resp and resp.get("ok"):
                    return {"ok": True, "engine": "tine", "completed": resp.get("completed", len(steps))}

        inputd_cmd = self._tine_action_to_inputd(action)
        if inputd_cmd is not None:
            resp = self._tine_send_inputd(inputd_cmd)
            if resp and resp.get("ok"):
                out: dict[str, Any] = {"ok": True, "engine": "tine", "fast_socket": True}
                if "x" in inputd_cmd:
                    out["x"], out["y"] = inputd_cmd["x"], inputd_cmd["y"]
                return out

        # CLI fallback if socket unavailable or returned error
        tine_bin = self._tine_bin()
        env = desktop_engines._desktop_env()
        if "move" in action:
            mv = action["move"] or {}
            pt = ((mv.get("target") or {}).get("point")) or {}
            sw, sh = self._screen_size
            px = max(1, min(sw - 1, int(round(float(pt.get("x", 0.5)) * sw))))
            py = max(1, min(sh - 1, int(round(float(pt.get("y", 0.5)) * sh))))
            p = subprocess.run([tine_bin, "move", f"{px},{py}"], capture_output=True, text=True, timeout=6.0, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine move failed").strip()[:160])
            return {"ok": True, "engine": "tine", "x": px, "y": py}

        if "click" in action:
            clk = action["click"] or {}
            pt = ((clk.get("target") or {}).get("point")) or {}
            nx = max(0.0, min(1.0, float(pt.get("x", 0.5))))
            ny = max(0.0, min(1.0, float(pt.get("y", 0.5))))
            sw, sh = self._screen_size
            px = max(1, min(sw - 1, int(round(nx * sw))))
            py = max(1, min(sh - 1, int(round(ny * sh))))
            button = str(clk.get("button") or "left").lower()
            if button not in ("left", "right", "middle"):
                button = "left"
            count = int(clk.get("count") or 1)
            argv = [tine_bin, "click", f"{px},{py}", "--button", button]
            if count >= 2:
                argv.append("--double")
            p = subprocess.run(argv, capture_output=True, text=True, timeout=8.0, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine click failed").strip()[:160])
            return {"ok": True, "engine": "tine", "x": px, "y": py, "output": p.stdout.strip()}

        if "text" in action:
            txt = str(action.get("text") or "")
            p = subprocess.run([tine_bin, "type", txt], capture_output=True, text=True, timeout=12.0, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine type failed").strip()[:160])
            return {"ok": True, "engine": "tine", "output": p.stdout.strip()}

        if "key" in action:
            chord = (action["key"] or {}).get("chord") or ["Return"]
            if isinstance(chord, str):
                chord = [chord]
            mapped = [_TINE_KEY_MAP.get(str(k).lower(), str(k)) for k in chord if str(k).strip()]
            combo = "+".join(mapped) or "Return"
            p = subprocess.run([tine_bin, "key", combo], capture_output=True, text=True, timeout=6.0, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine key failed").strip()[:160])
            return {"ok": True, "engine": "tine", "combo": combo, "output": p.stdout.strip()}

        if "scroll" in action:
            delta = int((action["scroll"] or {}).get("delta", -3))
            key_name = "Page_Down" if delta < 0 else "Page_Up"
            if abs(delta) <= 2:
                key_name = "Down" if delta < 0 else "Up"
            p = subprocess.run([tine_bin, "key", key_name], capture_output=True, text=True, timeout=6.0, env=env)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "tine scroll key failed").strip()[:160])
            return {"ok": True, "engine": "tine", "key": key_name}

        raise RuntimeError(f"Unsupported Tine action: {list(action.keys())}")

    # ------------------------------------------------------------------
    # DeskDive MCP backend (persistent warm process)
    # ------------------------------------------------------------------
    def _ensure_locked(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_mcp_locked()
        dd_bin = desktop_engines._resolve_deskdive_bin()
        if dd_bin is None:
            raise RuntimeError("DeskDive binary not found at ~/.local/bin/deskdive")
        proc = subprocess.Popen(
            [str(dd_bin), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=_deskdive_env(),
        )
        self._proc = proc
        self._req_id = 0
        self._rpc_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "jarvis-live-vision", "version": "2.0"},
            },
        )
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        return proc

    def _rpc_locked(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("DeskDive MCP process is not running")
        self._req_id += 1
        req = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("DeskDive MCP closed stdout")
        return json.loads(line)

    def _observe_deskdive(self, max_size: tuple[int, int] | None = (1280, 720)) -> dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                self._ensure_locked()
                t0 = time.perf_counter()
                args: dict[str, Any] = {}
                if max_size is not None:
                    args["max_size"] = [int(max_size[0]), int(max_size[1])]
                res = self._rpc_locked("tools/call", {"name": "desktop_observe", "arguments": args})
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if "error" in res:
                    err_msg = str(res["error"].get("message") or "DeskDive observe error")
                    if attempt == 0 and ("paused" in err_msg.lower() or "terminated" in err_msg.lower()):
                        if "terminated" in err_msg.lower():
                            self._close_mcp_locked()
                        else:
                            try:
                                self._rpc_locked("tools/call", {"name": "session_resume", "arguments": {}})
                            except Exception:
                                self._close_mcp_locked()
                        continue
                    raise RuntimeError(err_msg)
                result = res.get("result", {})
                png_bytes: bytes | None = None
                meta: dict[str, Any] = {}
                for item in result.get("content", []):
                    if item.get("type") == "image" and item.get("data"):
                        png_bytes = base64.b64decode(item["data"])
                    elif item.get("type") == "text" and item.get("text"):
                        try:
                            meta = json.loads(item["text"])
                        except Exception:
                            pass
                if png_bytes is None:
                    raise RuntimeError("DeskDive observe returned no image frame")
                env_obj = meta.get("envelope")
                if isinstance(env_obj, dict):
                    self._last_envelope = dict(env_obj)
                win = (meta.get("active_window") or {}).get("title") or ""
                return {
                    "png": png_bytes,
                    "dt_ms": dt_ms,
                    "width": int(meta.get("width") or 0),
                    "height": int(meta.get("height") or 0),
                    "window": str(win),
                    "envelope": env_obj,
                    "engine": "deskdive",
                }
            raise RuntimeError("DeskDive observe failed after recovery")

    def _act_deskdive(self, action: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                self._ensure_locked()
                # Fast path: reuse cached envelope from last observe() -> skips a full
                # redundant screenshot + PNG encode/decode on every action!
                if self._last_envelope is None or attempt > 0:
                    obs = self._rpc_locked("tools/call", {"name": "desktop_observe", "arguments": {"max_size": [320, 180]}})
                    if "error" in obs:
                        err_msg = str(obs["error"].get("message") or "")
                        if attempt == 0 and ("paused" in err_msg.lower() or "terminated" in err_msg.lower()):
                            self._last_envelope = None
                            self._close_mcp_locked()
                            continue
                        raise RuntimeError(err_msg or "DeskDive observe failed")
                    meta: dict[str, Any] = {}
                    for item in obs.get("result", {}).get("content", []):
                        if item.get("type") == "text":
                            meta = json.loads(item["text"])
                            break
                    self._last_envelope = dict(meta["envelope"])

                env = dict(self._last_envelope)
                env["seq"] = int(env["seq"]) + 1
                env["command_id"] = f"jarvis-act-{env['seq']}"
                res = self._rpc_locked(
                    "tools/call",
                    {"name": "desktop_act", "arguments": {"envelope": env, "action": action}},
                )
                if "error" in res:
                    err_msg = str(res["error"].get("message") or "")
                    self._last_envelope = None
                    if attempt == 0:
                        if "terminated" in err_msg.lower():
                            self._close_mcp_locked()
                        elif "paused" in err_msg.lower():
                            self._rpc_locked("tools/call", {"name": "session_resume", "arguments": {}})
                        continue
                    raise RuntimeError(err_msg or "DeskDive action failed")
                self._last_envelope = env
                return res.get("result", {})
            raise RuntimeError("DeskDive action failed after resume")

    # ------------------------------------------------------------------
    # Public unified API
    # ------------------------------------------------------------------
    def observe(self, max_size: tuple[int, int] | None = (1280, 720)) -> dict[str, Any]:
        """Capture a live GNOME Wayland frame using the configured desktop engine."""
        if self.active_engine() == "tine":
            return self._observe_tine(max_size=max_size)
        return self._observe_deskdive(max_size=max_size)

    def act(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute one desktop action using the configured desktop engine."""
        if self.active_engine() == "tine":
            return self._act_tine(action)
        return self._act_deskdive(action)

    def focus_window(self, app: str) -> str:
        if self.active_engine() == "tine":
            self._act_tine({"focus": app})
            return f"Tine focused {app}"
        return f"Focus requested for {app}"

    def click_norm(self, nx: float, ny: float, *, button: str = "left", count: int = 1) -> str:
        self.act({
            "click": {
                "target": {"point": {"x": max(0.0, min(1.0, float(nx))), "y": max(0.0, min(1.0, float(ny)))}},
                "button": button,
                "count": int(count),
            }
        })
        return f"{self.engine_label()} clicked ({nx:.3f}, {ny:.3f})"

    def _try_fast_path(self, prompt: str) -> tuple[bool, str] | None:
        """0-ms deterministic fast-path for direct physical input commands only (no hidden URL shortcuts)."""
        raw = prompt.strip()
        low = raw.lower()
        if low in ("scroll down", "انزل تحت", "انزل لتحت"):
            self.act({"scroll": {"target": {"point": {"x": 0.5, "y": 0.5}}, "delta": -4}})
            return True, "Scrolled down."
        if low in ("scroll up", "اطلع فوق", "اطلع لفوق"):
            self.act({"scroll": {"target": {"point": {"x": 0.5, "y": 0.5}}, "delta": 4}})
            return True, "Scrolled up."
        for prefix in ("focus ", "ركز على "):
            if low.startswith(prefix) and self.active_engine() == "tine":
                app = raw[len(prefix):].strip()
                if app:
                    self.act({"focus": app})
                    return True, f"Focused {app}."
        for prefix in ("type ", "اكتب "):
            if low.startswith(prefix):
                txt = raw[len(prefix):].strip()
                if txt:
                    self.act({"text": txt})
                    return True, f"Typed: {txt[:40]}"
        if low.startswith("press "):
            key = raw[6:].strip()
            if key:
                self.act({"key": {"chord": [key]}})
                return True, f"Pressed {key}"
        return None

    def _vision_decide(self, prompt: str, png_bytes: bytes, history: list[str]) -> dict[str, Any]:
        """Zero-thinking visual step: 960x540 JPEG -> Gemini 2.5 Flash / auto:vision (strict JSON) -> local Ollama GPU."""
        mime, b64, img_w, img_h = _compress_for_vision(png_bytes)
        focus_hint = (
            '  {"op":"focus","app":"Vivaldi","note":"Focusing Vivaldi window"}\n'
            if self.active_engine() == "tine"
            else ""
        )
        sys_msg = (
            f"You control a Linux desktop visually via mouse and keyboard. The screenshot is {img_w}x{img_h} pixels.\n"
            "NO THINKING. Return ONLY ONE valid JSON object with double-quoted keys.\n"
            f"Give integer pixel coordinates x in [0, {img_w}] and y in [0, {img_h}].\n"
            "VISUAL INTERACTION RULES:\n"
            "- Act physically on screen like a human: focus or click the Vivaldi browser icon on the bottom dock (red 'V' icon) if Vivaldi is not focused, click the address bar (or press Ctrl+l) to navigate to a site, click the YouTube search bar to search, and click the CENTER of the rectangular video THUMBNAIL image (left side of search results) to play a video.\n"
            "- CRITICAL SEARCH-BEFORE-CLICK RULE: NEVER click random videos on the YouTube homepage! Before clicking any video, verify that the creator or topic requested by the user (e.g. 'GothamChess') is VISIBLY written on that video's title/channel. If not, FIRST click the YouTube Search bar at the top center, type the exact search query, press Return, wait for matching results, and ONLY THEN click a matching video thumbnail!\n"
            "- NEVER use URL shortcuts — perform real mouse clicks and typing on screen.\n"
            "- NEVER click grey view-count/date metadata lines below video titles.\n"
            "- If a GNOME 'Share Screen' dialog blocks the screen, click its blue 'Share' button or 'Cancel'.\n"
            "- If the previous step already clicked a target and the screen did not change, choose a different coordinate.\n"
            "Allowed JSON actions (choose ONE action OR a short 'actions' batch of up to 4 safe sequential steps):\n"
            f"{focus_hint}"
            '  {"op":"click","x":300,"y":300,"note":"Clicking video thumbnail"}\n'
            '  {"op":"text","text":"youtube.com","note":"Typing website"}\n'
            '  {"op":"key","chord":["Return"],"note":"Pressing Enter"}\n'
            '  {"op":"scroll","x":480,"y":270,"delta":-4,"note":"Scrolling down"}\n'
            '  {"actions":[{"op":"click","x":400,"y":80},{"op":"text","text":"query"},{"op":"key","chord":["Return"]}],"note":"Search"}\n'
            '  {"op":"done","note":"Short summary once goal is visibly complete"}'
        )
        hist = "\n".join(history[-6:]) if history else "none"
        user_txt = f"Goal: {prompt}\nPrevious steps:\n{hist}\nReturn the SINGLE next JSON action:"
        txt = ""

        # 1. Fast, high-accuracy vision via Gemini Flash / auto:vision with strict JSON mode
        key = _free_llm_key()
        if key:
            for model_id in ("google-ai-studio/gemini-2.5-flash", "auto:vision"):
                payload = {
                    "model": model_id,
                    "temperature": 0.1,
                    "max_tokens": 160,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": sys_msg},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_txt},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ],
                        },
                    ],
                }
                req = urllib.request.Request(
                    "http://127.0.0.1:4000/v1/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10.0) as resp:
                        body = json.loads(resp.read().decode("utf-8", "replace"))
                    txt = strip_thinking(str(body["choices"][0]["message"].get("content") or ""))
                    if txt:
                        break
                except Exception:
                    txt = ""

        # 2. Automatic local GPU fallback (Ollama qwen3-vl:4b, format=json, think=false)
        if not txt:
            ol_payload = {
                "model": "qwen3-vl:4b",
                "stream": False,
                "think": False,
                "format": "json",
                "options": {"temperature": 0.1, "num_predict": 160},
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": user_txt, "images": [b64]},
                ],
            }
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=json.dumps(ol_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=18.0) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            txt = strip_thinking(str((body.get("message") or {}).get("content") or ""))

        m = _JSON_RE.search(txt)
        if not m:
            return {"op": "done", "note": txt[:140] or "Done."}
        raw_obj = m.group(0)
        dec = None
        try:
            dec = json.loads(raw_obj)
        except Exception:
            try:
                repaired = re.sub(r'([{,]\s*)([a-zA-Z_]\w*)(\s*:)', r'\1"\2"\3', raw_obj)
                dec = json.loads(repaired)
            except Exception:
                op_m = re.search(r"""(?:["'])?op(?:["'])?\s*:\s*["'](\w+)["']""", raw_obj)
                xm = re.search(r"""(?:["'])?x(?:["'])?\s*:\s*([\d.]+)""", raw_obj)
                ym = re.search(r"""(?:["'])?y(?:["'])?\s*:\s*([\d.]+)""", raw_obj)
                if op_m and xm and ym:
                    dec = {"op": op_m.group(1), "x": float(xm.group(1)), "y": float(ym.group(1)), "note": "Clicking target"}
                else:
                    return {"op": "done", "note": txt[:140] or "Done."}
        if isinstance(dec, dict) and "x" in dec and "y" in dec:
            nx, ny = _normalize_xy(dec["x"], dec["y"], img_w, img_h)
            dec["x"], dec["y"] = nx, ny
        if isinstance(dec, dict) and isinstance(dec.get("actions"), list):
            for step in dec["actions"]:
                if isinstance(step, dict) and "x" in step and "y" in step:
                    sx, sy = _normalize_xy(step["x"], step["y"], img_w, img_h)
                    step["x"], step["y"] = sx, sy
        return dec

    def _laya_decide_action(self, text: str) -> dict[str, Any]:
        """Query Jarvis's warm CUDA Laya System-1 model over IPC (falls back to 0ms heuristic)."""
        sample = str(text or "").strip()
        if not sample:
            return {"route": "desktop_action", "risk_prob": 0.0, "needs_confirm": False, "engine": "off"}
        try:
            from .. import ipc

            sock = paths.socket_path()
            if sock.exists():
                conn = ipc.ClientConn(str(sock))
                try:
                    if conn.connect(timeout=0.8):
                        reply = conn.request({"cmd": "decision_test", "text": sample}, timeout=4.0)
                    else:
                        reply = None
                finally:
                    conn.close()
                if isinstance(reply, dict) and reply.get("ok"):
                    return reply
        except Exception:
            pass
        try:
            from .laya_decision import heuristic_decide

            return heuristic_decide(sample).as_dict()
        except Exception:
            return {"route": "desktop_action", "risk_prob": 0.0, "needs_confirm": False, "engine": "fallback"}

    def _exec_single_op(self, step_obj: dict[str, Any]) -> tuple[bool, str]:
        op = str(step_obj.get("op") or "").lower()
        note = str(step_obj.get("note") or op)
        if op == "done":
            return True, note
        # Laya System-1 risk gate on destructive text/notes before injecting via Tine or DeskDive
        if op == "text":
            typed_txt = str(step_obj.get("text") or "")
            dec = self._laya_decide_action(typed_txt)
            if dec.get("needs_confirm"):
                return True, f"Blocked risky input by Laya ({dec.get('risk_prob', 0):.0%}): {typed_txt[:40]}"
            self.act({"text": typed_txt})
            time.sleep(0.08)
            return False, note
        if op == "focus" and step_obj.get("app") and self.active_engine() == "tine":
            self.act({"focus": str(step_obj["app"])})
            time.sleep(0.14)
        elif op == "open_url" and step_obj.get("url"):
            subprocess.Popen(
                ["flatpak", "run", "com.vivaldi.Vivaldi", str(step_obj["url"])],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            time.sleep(1.2)
        elif op == "click":
            cx = float(step_obj.get("x", 0.5))
            cy = float(step_obj.get("y", 0.5))
            self.click_norm(cx, cy)
            note = f"{note} ({cx:.2f},{cy:.2f})"
            time.sleep(0.15)
        elif op == "key":
            chord = step_obj.get("chord") or ["Return"]
            if isinstance(chord, str):
                chord = [chord]
            self.act({"key": {"chord": [str(k) for k in chord]}})
            time.sleep(0.12)
        elif op == "scroll":
            self.act({
                "scroll": {
                    "target": {"point": {"x": float(step_obj.get("x", 0.5)), "y": float(step_obj.get("y", 0.5))}},
                    "delta": int(step_obj.get("delta", -3)),
                }
            })
            time.sleep(0.10)
        return False, note

    def run_task(
        self,
        prompt: str,
        timeout: float = 65.0,
        *,
        on_progress: Callable[[str], None] | None = None,
        allow_high_risk: bool = False,
    ) -> tuple[bool, str]:
        """Run a 100% visual desktop task via Tine or DeskDive, gated by Laya System-1."""
        label = self.engine_label()
        if not self.available():
            missing = "~/.local/bin/tine" if self.active_engine() == "tine" else "~/.local/bin/deskdive"
            return False, f"{label} binary not found at {missing}"
        self._task_cancel.clear()
        started = time.monotonic()

        # System-1 Laya gate inside Tine/DeskDive before touching the desktop
        laya_dec = self._laya_decide_action(prompt)
        if on_progress:
            on_progress(
                f"Laya ({laya_dec.get('engine', 'laya')}): route={laya_dec.get('route')} · "
                f"risk={float(laya_dec.get('risk_prob', 0.0))*100:.0f}%"
            )
        if laya_dec.get("needs_confirm") and not allow_high_risk:
            return (
                False,
                f"Blocked high-risk desktop action by Laya ({float(laya_dec.get('risk_prob', 0.0))*100:.0f}% risk) — confirm first.",
            )

        try:
            fast = self._try_fast_path(prompt)
            if fast is not None:
                return fast

            history: list[str] = []
            max_steps = 12
            for step in range(1, max_steps + 1):
                if self._task_cancel.is_set() or (time.monotonic() - started) > timeout:
                    return False, "Stopped."
                if on_progress:
                    on_progress(f"Step {step}/{max_steps} ({label}): Observing screen…")
                obs = self.observe(max_size=(1280, 720))
                decision = self._vision_decide(prompt, obs["png"], history)
                note = str(decision.get("note") or decision.get("op") or "step")
                if on_progress:
                    on_progress(f"Step {step}/{max_steps} ({label}): {note}")
                if isinstance(decision.get("actions"), list) and decision["actions"]:
                    batch = decision["actions"][:4]
                    # Use single-round-trip inputd batch when all ops are physical inputs on Tine
                    for sub in batch:
                        done, sub_note = self._exec_single_op(sub)
                        if done:
                            return True, f"{sub_note} ({time.monotonic() - started:.1f}s)"
                        history.append(f"{step}. {sub.get('op')}: {sub_note}")
                    continue
                op = str(decision.get("op") or "").lower()
                if op == "done":
                    elapsed = time.monotonic() - started
                    return True, f"{note} ({elapsed:.1f}s)"
                if op in ("focus", "open_url", "click", "text", "key", "scroll"):
                    _, step_note = self._exec_single_op(decision)
                    history.append(f"{step}. {op}: {step_note}")
                else:
                    return True, note
            return True, f"Completed {max_steps} {label} steps ({time.monotonic() - started:.1f}s)."
        except Exception as exc:
            return False, f"{label} error: {exc}"

    def stop_task(self) -> None:
        self._task_cancel.set()
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._rpc_locked("tools/call", {"name": "session_stop", "arguments": {}})
                except Exception:
                    pass

    def _close_mcp_locked(self) -> None:
        self._last_envelope = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def close(self) -> None:
        self.stop_task()
        with self._lock:
            self._close_mcp_locked()
