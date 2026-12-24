#!/usr/bin/env python3
"""Persistent GNOME Wayland bridge for DeskDive.

Provides:
1. Live GNOME Wayland screen capture via org.freedesktop.portal.ScreenCast
   (with permanent persist_mode=2 restore_token shared with Jarvis) + GStreamer
   pipewiresrc -> raw RGBA frames in RAM.
2. Native Wayland input injection (mouse move/click/drag/scroll, key press/release,
   Unicode/ASCII text typing) via kernel /dev/uinput.

Protocol: line-delimited JSON on stdin/stdout.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Reuse Jarvis's screencast token so clicking "Share" once authorizes both.
TOKEN_PATH = Path.home() / ".local/state/jarvis-rk-800/screencast_token.json"
FRAME_PATH = Path("/dev/shm/deskdive_gnome_frame.rgba")
FRAME_TMP = Path("/dev/shm/deskdive_gnome_frame.rgba.tmp")
META_PATH = Path("/dev/shm/deskdive_gnome_frame.meta")
META_TMP = Path("/dev/shm/deskdive_gnome_frame.meta.tmp")
LOCK_PATH = Path("/dev/shm/deskdive_screencast.lock")
TOUCH_PATH = Path("/dev/shm/deskdive_capture_touch")
# Auto-close persistent PipeWire ScreenCast after idle to prevent Mutter 49 + NVIDIA VRAM/RAM leak.
IDLE_CLOSE_SECONDS = max(5.0, float(os.environ.get("DESKDIVE_STREAM_IDLE_SEC", "25")))


def _gui_env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    env.setdefault("DISPLAY", ":0")
    return env


_CACHED_SCREEN_SIZE: tuple[int, int] | None = None


def _screen_size() -> tuple[int, int]:
    global _CACHED_SCREEN_SIZE
    if _CACHED_SCREEN_SIZE is not None:
        return _CACHED_SCREEN_SIZE
    try:
        from gi.repository import Gio

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.gnome.Mutter.DisplayConfig",
            "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig",
            "GetCurrentState",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        data = res.unpack()
        if isinstance(data, tuple) and len(data) >= 2:
            for mon in data[1]:
                for mode in mon[1]:
                    if len(mode) >= 7 and isinstance(mode[6], dict) and mode[6].get("is-current"):
                        _CACHED_SCREEN_SIZE = (int(mode[1]), int(mode[2]))
                        return _CACHED_SCREEN_SIZE
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            [
                "/usr/bin/gdbus", "call", "--session",
                "--dest", "org.gnome.Mutter.DisplayConfig",
                "--object-path", "/org/gnome/Mutter/DisplayConfig",
                "--method", "org.gnome.Mutter.DisplayConfig.GetCurrentState",
            ],
            text=True,
            timeout=3,
            env=_gui_env(),
        )
        m = re.search(r"\((\d+),\s*(\d+),\s*[\d.]+,\s*[\d.]+,\s*\[[^\]]*\],\s*\{[^}]*'is-current':\s*<true>", out)
        if m:
            _CACHED_SCREEN_SIZE = (int(m.group(1)), int(m.group(2)))
            return _CACHED_SCREEN_SIZE
    except Exception:
        pass
    _CACHED_SCREEN_SIZE = (1920, 1080)
    return _CACHED_SCREEN_SIZE


def _load_token() -> str:
    try:
        if TOKEN_PATH.exists():
            data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            return str(data.get("restore_token") or "").strip()
    except Exception:
        pass
    return ""


def _save_token(token: str) -> None:
    if not token:
        return
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(json.dumps({"restore_token": token, "saved_at": time.time()}), encoding="utf-8")
        os.chmod(TOKEN_PATH, 0o600)
    except Exception:
        pass


def _open_screencast(timeout: float = 45.0):
    from jeepney import DBusAddress, MatchRule, MessageType, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    env = _gui_env()
    os.environ.update({
        "DBUS_SESSION_BUS_ADDRESS": env["DBUS_SESSION_BUS_ADDRESS"],
        "XDG_RUNTIME_DIR": env["XDG_RUNTIME_DIR"],
    })
    conn = open_dbus_connection(bus="SESSION", enable_fds=True)
    portal = DBusAddress(
        "/org/freedesktop/portal/desktop",
        bus_name="org.freedesktop.portal.Desktop",
        interface="org.freedesktop.portal.ScreenCast",
    )
    req_rule = MatchRule(
        type="signal",
        interface="org.freedesktop.portal.Request",
        member="Response",
    )
    conn.send_and_get_reply(
        new_method_call(
            DBusAddress("/org/freedesktop/DBus", "org.freedesktop.DBus", "org.freedesktop.DBus"),
            "AddMatch",
            "s",
            (req_rule.serialise(),),
        )
    )
    sender_part = conn.unique_name.lstrip(":").replace(".", "_")
    buffered: dict[str, tuple[int, dict]] = {}

    def _call(method: str, sig: str, body: tuple, wait_s: float = timeout) -> tuple[int, dict]:
        reply = conn.send_and_get_reply(new_method_call(portal, method, sig, body))
        if reply.header.message_type == MessageType.error:
            raise RuntimeError(f"{method} failed: {reply.body}")
        req_path = reply.body[0]
        if req_path in buffered:
            return buffered.pop(req_path)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            try:
                msg = conn.receive(timeout=rem)
            except TimeoutError:
                break
            if msg.header.message_type == MessageType.signal:
                path = msg.header.fields.get(1)
                if path == req_path:
                    return int(msg.body[0]), dict(msg.body[1])
                if path:
                    buffered[path] = (int(msg.body[0]), dict(msg.body[1]))
        raise RuntimeError(f"ScreenCast {method} timed out waiting for GNOME Share approval.")

    def _unwrap(v: Any) -> Any:
        if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str):
            return v[1]
        return v

    try:
        tok = f"dd_{int(time.time() * 1000)}_{os.getpid()}"
        sess_tok = f"dds_{int(time.time() * 1000)}_{os.getpid()}"
        code, res = _call(
            "CreateSession",
            "a{sv}",
            ({"handle_token": ("s", tok), "session_handle_token": ("s", sess_tok)},),
        )
        if code != 0:
            raise RuntimeError(f"CreateSession response={code}")
        session_handle = _unwrap(res.get("session_handle")) or (
            f"/org/freedesktop/portal/desktop/session/{sender_part}/{sess_tok}"
        )

        sel_opts: dict[str, Any] = {
            "handle_token": ("s", f"ddsel_{int(time.time() * 1000)}"),
            "types": ("u", 1),          # MONITOR
            "multiple": ("b", False),
            "cursor_mode": ("u", 2),    # EMBEDDED
            "persist_mode": ("u", 2),   # PERSIST UNTIL EXPLICITLY REVOKED
        }
        saved = _load_token()
        if saved:
            sel_opts["restore_token"] = ("s", saved)

        code, _ = _call("SelectSources", "oa{sv}", (session_handle, sel_opts))
        if code != 0:
            raise RuntimeError(f"SelectSources response={code}")

        code, res = _call(
            "Start",
            "osa{sv}",
            (session_handle, "", {"handle_token": ("s", f"ddst_{int(time.time() * 1000)}")}),
            wait_s=timeout,
        )
        if code != 0:
            raise RuntimeError(f"ScreenCast Start cancelled/refused (code={code})")

        new_tok = _unwrap(res.get("restore_token"))
        if isinstance(new_tok, str) and new_tok:
            _save_token(new_tok)

        streams = _unwrap(res.get("streams")) or []
        if not streams:
            raise RuntimeError("No PipeWire streams returned by GNOME ScreenCast.")
        node_id, props = streams[0]
        size = _unwrap(props.get("size")) if isinstance(props, dict) else None
        if isinstance(size, (list, tuple)) and len(size) == 2 and size[0] and size[1]:
            w, h = int(size[0]), int(size[1])
        else:
            w, h = _screen_size()

        fd_reply = conn.send_and_get_reply(
            new_method_call(portal, "OpenPipeWireRemote", "oa{sv}", (session_handle, {}))
        )
        if fd_reply.header.message_type == MessageType.error:
            raise RuntimeError(f"OpenPipeWireRemote failed: {fd_reply.body}")
        pw_fd = fd_reply.body[0]
        return conn, pw_fd, int(node_id), w, h
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise


def _read_shared_frame(max_age: float = 3.0) -> tuple[str, int, int] | None:
    try:
        if not META_PATH.exists() or not FRAME_PATH.exists():
            return None
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        ts = float(meta.get("ts") or 0.0)
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        if w <= 0 or h <= 0 or (time.time() - ts) > max_age:
            return None
        if FRAME_PATH.stat().st_size != w * h * 4:
            return None
        return str(FRAME_PATH), w, h
    except Exception:
        return None


_WRITE_LOCK = threading.Lock()


def _write_shared_frame(data: bytes, w: int, h: int) -> None:
    pid = os.getpid()
    ftmp = Path(f"{FRAME_TMP}.{pid}")
    mtmp = Path(f"{META_TMP}.{pid}")
    with _WRITE_LOCK:
        ftmp.write_bytes(data)
        os.replace(ftmp, FRAME_PATH)
        mtmp.write_text(
            json.dumps({"width": w, "height": h, "ts": time.time(), "pid": pid}),
            encoding="utf-8",
        )
        os.replace(mtmp, META_PATH)


class ScreenStream:
    """Keeps a single shared GNOME ScreenCast PipeWire -> RGBA stream warm in /dev/shm.

    Leader-Follower model:
    - First DeskDive client acquires an exclusive flock on LOCK_PATH and streams
      10 fps RGBA frames into /dev/shm/deskdive_gnome_frame.rgba.
    - All concurrent DeskDive clients (Jarvis, OpenCode, Antigravity) read the
      shared live frame in <1ms with zero duplicate GNOME ScreenCast sessions.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leader_fd = None
        self._conn = None
        self._pw_fd = None
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._latest: bytes | None = None
        self._frame_seq = 0
        self._last_written_seq = -1
        self._width = 0
        self._height = 0
        self._last_err = ""
        self._last_capture_wall = 0.0
        self._watchdog: threading.Thread | None = None

    @staticmethod
    def _touch_activity() -> float:
        now = time.time()
        try:
            TOUCH_PATH.write_text(f"{now:.3f}", encoding="utf-8")
        except Exception:
            pass
        return now

    def _last_activity_wall(self) -> float:
        ts = self._last_capture_wall
        try:
            if TOUCH_PATH.exists():
                ts = max(ts, TOUCH_PATH.stat().st_mtime)
        except Exception:
            pass
        return ts

    def _ensure_watchdog_locked(self) -> None:
        if self._watchdog is not None and self._watchdog.is_alive():
            return

        def _watch() -> None:
            while True:
                time.sleep(2.0)
                with self._lock:
                    if self._proc is None:
                        return
                    if (time.time() - self._last_activity_wall()) >= IDLE_CLOSE_SECONDS:
                        self._close_locked(keep_leader=False)
                        return

        w = threading.Thread(target=_watch, daemon=True)
        w.start()
        self._watchdog = w

    def _try_acquire_leader_locked(self) -> bool:
        if self._leader_fd is not None:
            return True
        try:
            fd = open(LOCK_PATH, "a+b")
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._leader_fd = fd
            return True
        except BlockingIOError:
            try:
                fd.close()
            except Exception:
                pass
            return False
        except Exception:
            return True

    def _release_leader_locked(self) -> None:
        if self._leader_fd is not None:
            try:
                fcntl.flock(self._leader_fd.fileno(), fcntl.LOCK_UN)
                self._leader_fd.close()
            except Exception:
                pass
            self._leader_fd = None

    def _start_locked(self, timeout: float = 45.0) -> None:
        if self._proc is not None and self._proc.poll() is None and self._latest is not None:
            return
        self._close_locked(keep_leader=True)
        if not shutil.which("gst-launch-1.0"):
            raise RuntimeError("gst-launch-1.0 is not installed")
        conn, pw_fd, node_id, w, h = _open_screencast(timeout=timeout)
        fd_num = pw_fd.fileno()
        os.set_inheritable(fd_num, True)
        cmd = [
            "gst-launch-1.0", "-q",
            "pipewiresrc", f"fd={fd_num}", f"path={node_id}", "do-timestamp=true",
            "!", "videorate",
            "!", "video/x-raw,framerate=20/1",
            "!", "videoconvert",
            "!", f"video/x-raw,format=RGBA,width={w},height={h}",
            "!", "fdsink", "fd=1",
        ]
        proc = subprocess.Popen(
            cmd,
            pass_fds=(fd_num,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_gui_env(),
        )
        self._conn = conn
        self._pw_fd = pw_fd
        self._proc = proc
        self._width = w
        self._height = h
        self._latest = None
        self._last_err = ""
        self._stop.clear()
        self._ready.clear()

        frame_bytes = w * h * 4

        def _read_loop() -> None:
            assert proc.stdout is not None
            try:
                while not self._stop.is_set():
                    buf = bytearray(frame_bytes)
                    view = memoryview(buf)
                    got = 0
                    while got < frame_bytes:
                        n = proc.stdout.readinto(view[got:])
                        if not n:
                            return
                        got += n
                    data = bytes(buf)
                    self._latest = data
                    self._frame_seq += 1
                    try:
                        _write_shared_frame(data, w, h)
                        self._last_written_seq = self._frame_seq
                    except Exception:
                        pass
                    self._ready.set()
            except Exception as exc:
                self._last_err = str(exc)

        t = threading.Thread(target=_read_loop, daemon=True)
        t.start()
        self._reader = t
        self._last_capture_wall = self._touch_activity()
        self._ensure_watchdog_locked()

    def capture(self, timeout: float = 45.0) -> tuple[str, int, int]:
        self._last_capture_wall = self._touch_activity()
        # Fast follower path: if another DeskDive bridge is already streaming,
        # reuse its live /dev/shm RGBA frame in <1ms!
        with self._lock:
            is_leader = self._try_acquire_leader_locked()
            if not is_leader:
                shared = _read_shared_frame(max_age=3.0)
                if shared is not None:
                    return shared
        if not is_leader:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                shared = _read_shared_frame(max_age=3.0)
                if shared is not None:
                    return shared
                time.sleep(0.05)
            # Re-check leadership in case previous leader exited while waiting
            with self._lock:
                is_leader = self._try_acquire_leader_locked()
                if not is_leader:
                    shared = _read_shared_frame(max_age=10.0)
                    if shared is not None:
                        return shared
                    raise RuntimeError("Active DeskDive stream leader has not produced a frame yet")

        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._latest is None:
                self._start_locked(timeout=timeout)
        if not self._ready.wait(timeout=8.0):
            err = self._last_err
            if self._proc and self._proc.stderr and self._proc.poll() is not None:
                try:
                    err = self._proc.stderr.read().decode("utf-8", errors="ignore")[:240]
                except Exception:
                    pass
            with self._lock:
                self._close_locked()
            raise RuntimeError(f"Timed out waiting for PipeWire RGBA frame: {err}")
        data = self._latest
        if not data:
            raise RuntimeError("Empty frame buffer")
        if self._last_written_seq != self._frame_seq:
            _write_shared_frame(data, self._width, self._height)
            self._last_written_seq = self._frame_seq
        return str(FRAME_PATH), self._width, self._height

    def _close_locked(self, keep_leader: bool = False) -> None:
        self._stop.set()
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
        if self._pw_fd is not None:
            try:
                self._pw_fd.close()
            except Exception:
                pass
            self._pw_fd = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        self._latest = None
        self._ready.clear()
        if not keep_leader:
            for p in (FRAME_PATH, META_PATH):
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
            self._release_leader_locked()

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class UInputController:
    """Native Wayland pointer & keyboard injection via /dev/uinput."""

    SHIFT_MAP: dict[str, tuple[str, bool]] = {
        " ": ("KEY_SPACE", False), "\n": ("KEY_ENTER", False), "\t": ("KEY_TAB", False),
        "-": ("KEY_MINUS", False), "_": ("KEY_MINUS", True),
        "=": ("KEY_EQUAL", False), "+": ("KEY_EQUAL", True),
        "[": ("KEY_LEFTBRACE", False), "{": ("KEY_LEFTBRACE", True),
        "]": ("KEY_RIGHTBRACE", False), "}": ("KEY_RIGHTBRACE", True),
        "\\": ("KEY_BACKSLASH", False), "|": ("KEY_BACKSLASH", True),
        ";": ("KEY_SEMICOLON", False), ":": ("KEY_SEMICOLON", True),
        "'": ("KEY_APOSTROPHE", False), '"': ("KEY_APOSTROPHE", True),
        ",": ("KEY_COMMA", False), "<": ("KEY_COMMA", True),
        ".": ("KEY_DOT", False), ">": ("KEY_DOT", True),
        "/": ("KEY_SLASH", False), "?": ("KEY_SLASH", True),
        "`": ("KEY_GRAVE", False), "~": ("KEY_GRAVE", True),
        "!": ("KEY_1", True), "@": ("KEY_2", True), "#": ("KEY_3", True),
        "$": ("KEY_4", True), "%": ("KEY_5", True), "^": ("KEY_6", True),
        "&": ("KEY_7", True), "*": ("KEY_8", True), "(": ("KEY_9", True),
        ")": ("KEY_0", True),
    }

    KEY_ALIASES: dict[str, str] = {
        "ctrl": "KEY_LEFTCTRL", "control": "KEY_LEFTCTRL", "control_l": "KEY_LEFTCTRL",
        "control_r": "KEY_RIGHTCTRL",
        "alt": "KEY_LEFTALT", "alt_l": "KEY_LEFTALT", "alt_r": "KEY_RIGHTALT",
        "shift": "KEY_LEFTSHIFT", "shift_l": "KEY_LEFTSHIFT", "shift_r": "KEY_RIGHTSHIFT",
        "super": "KEY_LEFTMETA", "super_l": "KEY_LEFTMETA", "meta": "KEY_LEFTMETA",
        "win": "KEY_LEFTMETA", "cmd": "KEY_LEFTMETA", "command": "KEY_LEFTMETA",
        "enter": "KEY_ENTER", "return": "KEY_ENTER",
        "esc": "KEY_ESC", "escape": "KEY_ESC",
        "tab": "KEY_TAB", "space": "KEY_SPACE",
        "backspace": "KEY_BACKSPACE", "delete": "KEY_DELETE", "del": "KEY_DELETE",
        "insert": "KEY_INSERT",
        "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT", "right": "KEY_RIGHT",
        "home": "KEY_HOME", "end": "KEY_END",
        "pageup": "KEY_PAGEUP", "page_up": "KEY_PAGEUP", "prior": "KEY_PAGEUP",
        "pagedown": "KEY_PAGEDOWN", "page_down": "KEY_PAGEDOWN", "next": "KEY_PAGEDOWN",
        "capslock": "KEY_CAPSLOCK", "caps_lock": "KEY_CAPSLOCK",
        "print": "KEY_SYSRQ", "minus": "KEY_MINUS", "equal": "KEY_EQUAL",
        "plus": "KEY_EQUAL", "slash": "KEY_SLASH", "backslash": "KEY_BACKSLASH",
        "period": "KEY_DOT", "comma": "KEY_COMMA", "semicolon": "KEY_SEMICOLON",
    }

    def __init__(self) -> None:
        self._ui = None
        self._e = None
        self._w, self._h = _screen_size()
        self._last_x = self._w // 2
        self._last_y = self._h // 2
        self._held_keys: set[int] = set()
        self._held_btns: set[int] = set()

    @staticmethod
    def _vcursor_notify(x: int, y: int, label: str = "DeskDive", *, mode: str = "look", ripple: bool = False) -> None:
        """Fire-and-forget Unix DGRAM ping (<0.2ms) to Jarvis holographic Virtual AI Cursor."""
        try:
            import socket as _sock
            sock_path = f"/run/user/{os.getuid()}/jarvis-rk-800/vcursor.sock"
            if not os.path.exists(sock_path):
                return
            payload = json.dumps({
                "cmd": "point",
                "x": int(x),
                "y": int(y),
                "label": str(label or "DeskDive")[:48],
                "mode": str(mode or "look").lower(),
                "ripple": bool(ripple),
                "ttl_ms": 2800 if ripple else 1800,
            }, ensure_ascii=False).encode("utf-8")
            with _sock.socket(_sock.AF_UNIX, _sock.SOCK_DGRAM) as s:
                s.setblocking(False)
                s.sendto(payload, sock_path)
        except Exception:
            pass

    def _ensure(self):
        if self._ui is not None:
            return self._ui
        from evdev import AbsInfo, UInput, ecodes as e

        self._w, self._h = _screen_size()
        keys = [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE]
        for code in range(1, 128):
            if code in e.KEY:
                keys.append(code)
        cap = {
            e.EV_KEY: keys,
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(value=self._w // 2, min=0, max=max(1, self._w - 1), fuzz=0, flat=0, resolution=0)),
                (e.ABS_Y, AbsInfo(value=self._h // 2, min=0, max=max(1, self._h - 1), fuzz=0, flat=0, resolution=0)),
            ],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
        }
        self._ui = UInput(cap, name="deskdive-wayland-input")
        self._e = e
        time.sleep(0.10)
        return self._ui

    def move(self, x: int, y: int) -> None:
        ui = self._ensure()
        e = self._e
        cx = max(0, min(self._w - 1, int(x)))
        cy = max(0, min(self._h - 1, int(y)))
        self._last_x, self._last_y = cx, cy
        self._vcursor_notify(cx, cy, "DeskDive", mode="look", ripple=False)
        ui.write(e.EV_ABS, e.ABS_X, cx)
        ui.write(e.EV_ABS, e.ABS_Y, cy)
        ui.syn()

    def button(self, btn: str, pressed: bool) -> None:
        ui = self._ensure()
        e = self._e
        code = {"left": e.BTN_LEFT, "middle": e.BTN_MIDDLE, "right": e.BTN_RIGHT}.get(btn, e.BTN_LEFT)
        if pressed:
            self._vcursor_notify(
                self._last_x,
                self._last_y,
                f"DeskDive · {btn.title()} Click",
                mode="click",
                ripple=True,
            )
        ui.write(e.EV_KEY, code, 1 if pressed else 0)
        ui.syn()
        if pressed:
            self._held_btns.add(code)
        else:
            self._held_btns.discard(code)

    def wheel(self, delta: int) -> None:
        ui = self._ensure()
        e = self._e
        step = 1 if delta > 0 else -1
        for _ in range(max(1, min(10, abs(delta)))):
            ui.write(e.EV_REL, e.REL_WHEEL, step)
            ui.syn()
            time.sleep(0.004)

    def _resolve_key(self, name: str) -> tuple[int, bool]:
        e = self._e
        if e is None:
            from evdev import ecodes as e
            self._e = e

        raw = name.strip()
        low = raw.lower()
        if low in self.KEY_ALIASES:
            return getattr(e, self.KEY_ALIASES[low]), False
        if len(raw) == 1:
            if raw.isalpha():
                return getattr(e, f"KEY_{raw.upper()}"), raw.isupper()
            if raw.isdigit():
                return getattr(e, f"KEY_{raw}"), False
            if raw in self.SHIFT_MAP:
                kname, shift = self.SHIFT_MAP[raw]
                return getattr(e, kname), shift
        upper = raw.upper()
        if upper.startswith("F") and upper[1:].isdigit():
            val = getattr(e, f"KEY_{upper}", None)
            if val is not None:
                return val, False
        val = getattr(e, f"KEY_{upper}", None)
        if val is not None:
            return val, False
        raise ValueError(f"Unsupported key: {name}")

    def key(self, name: str, pressed: bool) -> None:
        from evdev import ecodes as e

        ui = self._ensure()
        code, _shift = self._resolve_key(name)
        ui.write(e.EV_KEY, code, 1 if pressed else 0)
        ui.syn()
        if pressed:
            self._held_keys.add(code)
        else:
            self._held_keys.discard(code)

    def type_text(self, text: str) -> None:
        ui = self._ensure()
        e = self._e
        for ch in text:
            if ch.isalpha() and ch.isascii():
                code = getattr(e, f"KEY_{ch.upper()}", None)
                shift = ch.isupper()
            elif ch.isdigit():
                code = getattr(e, f"KEY_{ch}", None)
                shift = False
            elif ch in self.SHIFT_MAP:
                kname, shift = self.SHIFT_MAP[ch]
                code = getattr(e, kname, None)
            else:
                code = None
                shift = False
            if code is None:
                continue
            if shift:
                ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 1)
                ui.syn()
            ui.write(e.EV_KEY, code, 1)
            ui.syn()
            time.sleep(0.002)
            ui.write(e.EV_KEY, code, 0)
            ui.syn()
            if shift:
                ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 0)
                ui.syn()
            time.sleep(0.003)

    def release_all(self) -> None:
        if self._ui is None:
            return
        from evdev import ecodes as e

        for code in list(self._held_btns):
            self._ui.write(e.EV_KEY, code, 0)
        for code in list(self._held_keys):
            self._ui.write(e.EV_KEY, code, 0)
        self._held_btns.clear()
        self._held_keys.clear()
        self._ui.syn()

    def close(self) -> None:
        self.release_all()
        if self._ui is not None:
            try:
                self._ui.close()
            except Exception:
                pass
            self._ui = None


def main() -> int:
    stream = ScreenStream()
    uinput = UInputController()

    def _cleanup(*_args) -> None:
        stream.close()
        uinput.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _cleanup)
    signal.signal(signal.SIGINT, _cleanup)

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                op = req.get("op")
                if op == "ping":
                    resp = {"ok": True}
                elif op == "capture":
                    path, w, h = stream.capture(timeout=float(req.get("timeout", 45.0)))
                    resp = {"ok": True, "path": path, "width": w, "height": h}
                elif op == "move":
                    uinput.move(int(req["x"]), int(req["y"]))
                    resp = {"ok": True}
                elif op == "button":
                    uinput.button(str(req["button"]), bool(req["pressed"]))
                    resp = {"ok": True}
                elif op == "wheel":
                    uinput.wheel(int(req["delta"]))
                    resp = {"ok": True}
                elif op == "key":
                    uinput.key(str(req["key"]), bool(req["pressed"]))
                    resp = {"ok": True}
                elif op == "text":
                    uinput.type_text(str(req["text"]))
                    resp = {"ok": True}
                elif op == "release_all":
                    uinput.release_all()
                    resp = {"ok": True}
                elif op == "quit":
                    sys.stdout.write(json.dumps({"ok": True}) + "\n")
                    sys.stdout.flush()
                    break
                else:
                    resp = {"ok": False, "error": f"Unknown op: {op}"}
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    finally:
        stream.close()
        uinput.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
