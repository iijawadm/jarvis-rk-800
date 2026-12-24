"""Full GNOME Wayland live screen vision & kernel-level desktop control.

- Live screen capture via official XDG Desktop Portal ScreenCast (`persist_mode=2`,
  permanent GNOME `restore_token`) + GStreamer `pipewiresrc` into RAM tmpfs
  (`/run/user/<uid>/jarvis-live-screen.jpg`).
- Native Wayland mouse & keyboard input via `/dev/uinput` (`evdev.UInput`), with
  automatic `wl-copy` + Ctrl+V fallback for Arabic / Unicode text.
- Live visual Q&A via local vision model (`qwen3-vl:4b` on Ollama) so Jarvis &
  OpenCode can answer "what's on my screen?" / "إيش هذا اللي قدامي؟" and locate
  exact `(x, y)` coordinates of icons and buttons.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from ... import paths as rkpaths
from . import apps as app_actions
from . import screen as screen_actions

UID = os.getuid()
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{UID}")
LIVE_FRAME_PATH = RUNTIME_DIR / "jarvis-live-screen.jpg"
LIVE_FRAME_TMP = RUNTIME_DIR / "jarvis-live-screen.tmp.jpg"
TOKEN_PATH = rkpaths.STATE_DIR / "screencast_token.json"
DEFAULT_VISION_MODEL = "qwen3-vl:4b"
OLLAMA_URL = "http://127.0.0.1:11434"


def _ensure_gui_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", str(RUNTIME_DIR))
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={RUNTIME_DIR}/bus")
    if not env.get("WAYLAND_DISPLAY") and (RUNTIME_DIR / "wayland-0").exists():
        env["WAYLAND_DISPLAY"] = "wayland-0"
    env.setdefault("DISPLAY", ":0")
    return env


def screen_size() -> tuple[int, int]:
    """Query primary monitor logical resolution from GNOME Mutter DisplayConfig."""
    try:
        out = subprocess.run(
            [
                "/usr/bin/gdbus", "call", "--session",
                "--dest", "org.gnome.Mutter.DisplayConfig",
                "--object-path", "/org/gnome/Mutter/DisplayConfig",
                "--method", "org.gnome.Mutter.DisplayConfig.GetCurrentState",
            ],
            capture_output=True, text=True, timeout=3, env=_ensure_gui_env(),
        )
        text = out.stdout or ""
        # Current mode is marked with 'is-current': <true>
        m = re.search(r"'(\d+)x(\d+)@[\d.]+'.*?'is-current': <true>", text)
        if not m:
            m = re.search(r"\('(\d+)x(\d+)@[\d.]+',\s*(\d+),\s*(\d+)", text)
            if m:
                return int(m.group(3)), int(m.group(4))
        else:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return 1920, 1080


# ---------------------------------------------------------------------------
# Token persistence for official GNOME ScreenCast portal (persist_mode=2)
# ---------------------------------------------------------------------------

def load_restore_token() -> str:
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
        return str(data.get("restore_token") or "").strip()
    except (OSError, ValueError):
        return ""


def save_restore_token(token: str) -> None:
    if not token:
        return
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = TOKEN_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"restore_token": token, "updated": time.time()}, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_PATH)
    except OSError:
        pass


def live_frame_fresh(max_age: float = 5.0) -> Path | None:
    """Return LIVE_FRAME_PATH if a background ScreenCast daemon updated it recently."""
    try:
        st = LIVE_FRAME_PATH.stat()
        if st.st_size > 2000 and (time.time() - st.st_mtime) <= max_age:
            return LIVE_FRAME_PATH
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------
# XDG Desktop Portal ScreenCast + GStreamer pipewiresrc
# ---------------------------------------------------------------------------

def _open_screencast_session(timeout: float = 45.0):
    """Open an XDG ScreenCast session and return (conn, pw_fd_obj, node_id, size)."""
    from jeepney import DBusAddress, HeaderFields, MatchRule, MessageType, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    env = _ensure_gui_env()
    for k in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "DISPLAY"):
        if k in env and not os.environ.get(k):
            os.environ[k] = env[k]

    conn = open_dbus_connection(bus="SESSION", enable_fds=True)
    portal = DBusAddress(
        "/org/freedesktop/portal/desktop",
        bus_name="org.freedesktop.portal.Desktop",
        interface="org.freedesktop.portal.ScreenCast",
    )
    rule = MatchRule(
        type="signal",
        interface="org.freedesktop.portal.Request",
        member="Response",
    )
    conn.send_and_get_reply(
        new_method_call(
            DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                        interface="org.freedesktop.DBus"),
            "AddMatch", "s", (rule.serialise(),),
        )
    )

    def _call_and_wait(method: str, sig: str, body: tuple, wait_s: float = timeout) -> tuple[int, dict]:
        """Call a portal method while buffering Request.Response signals so instant replies are never dropped."""
        with conn.filter(rule) as queue:
            reply = conn.send_and_get_reply(new_method_call(portal, method, sig, body))
            if reply.header.message_type is MessageType.error:
                raise RuntimeError(f"{method} failed: {reply.body}")
            req_path = reply.body[0]
            deadline = time.time() + wait_s
            while time.time() < deadline:
                # Drain any signal already buffered during send_and_get_reply
                while queue:
                    sig_msg = queue.popleft()
                    if sig_msg.header.fields.get(HeaderFields.path) == req_path:
                        code, results = sig_msg.body
                        return int(code), dict(results or {})
                try:
                    sig_msg = conn.recv_until_filtered(queue, timeout=min(2.0, max(0.2, deadline - time.time())))
                except TimeoutError:
                    continue
                if sig_msg.header.fields.get(HeaderFields.path) == req_path:
                    code, results = sig_msg.body
                    return int(code), dict(results or {})
        raise RuntimeError(f"ScreenCast {method} timed out waiting for portal response.")

    def _unwrap(v: Any) -> Any:
        if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str):
            return v[1]
        return v

    tok = f"jarvis_{int(time.time() * 1000)}_{os.getpid()}"
    try:
        # 1. CreateSession
        code, res = _call_and_wait(
            "CreateSession", "a{sv}",
            ({
                "handle_token": ("s", tok + "_c"),
                "session_handle_token": ("s", tok + "_s"),
            },),
            wait_s=15.0,
        )
        if code != 0:
            raise RuntimeError(f"CreateSession refused (code={code})")
        session_handle = str(_unwrap(res.get("session_handle", "")))
        if not session_handle:
            raise RuntimeError("ScreenCast CreateSession returned no session_handle.")

        # 2. SelectSources (monitor + embedded cursor + persist_mode=2 + saved restore_token)
        select_opts: dict[str, tuple[str, Any]] = {
            "handle_token": ("s", tok + "_sel"),
            "types": ("u", 1),          # 1 = MONITOR
            "multiple": ("b", False),
            "cursor_mode": ("u", 2),    # 2 = EMBEDDED cursor in frames
            "persist_mode": ("u", 2),   # 2 = Persist until explicitly revoked
        }
        saved = load_restore_token()
        if saved:
            select_opts["restore_token"] = ("s", saved)

        code, _ = _call_and_wait("SelectSources", "oa{sv}", (session_handle, select_opts), wait_s=15.0)
        if code != 0:
            raise RuntimeError(f"SelectSources refused (code={code})")

        # 3. Start (silent when restore_token is valid; shows native GNOME Share dialog once otherwise)
        code, res = _call_and_wait(
            "Start", "osa{sv}",
            (session_handle, "", {"handle_token": ("s", tok + "_st")}),
            wait_s=timeout,
        )
        if code != 0:
            raise RuntimeError(f"ScreenCast Start cancelled or refused (code={code})")

        new_token = str(_unwrap(res.get("restore_token", "")) or "")
        if new_token:
            save_restore_token(new_token)

        streams = _unwrap(res.get("streams", [])) or []
        if not streams:
            raise RuntimeError("ScreenCast Start returned no video streams.")
        node_id = int(streams[0][0])
        props = streams[0][1] if len(streams[0]) > 1 and isinstance(streams[0][1], dict) else {}
        size = _unwrap(props.get("size")) or screen_size()

        # 4. OpenPipeWireRemote -> returns a FileDescriptor
        r = conn.send_and_get_reply(
            new_method_call(portal, "OpenPipeWireRemote", "oa{sv}", (session_handle, {}))
        )
        if r.header.message_type is MessageType.error:
            raise RuntimeError(f"OpenPipeWireRemote failed: {r.body}")
        pw_fd = r.body[0]
        return conn, pw_fd, node_id, size
    except Exception:
        conn.close()
        raise


def capture_screencast_frame(out_path: Path | None = None, timeout: float = 45.0) -> tuple[bool, str, Path | None]:
    """Grab one crisp JPEG/PNG frame from GNOME Wayland via ScreenCast + GStreamer."""
    if not shutil.which("gst-launch-1.0"):
        return False, "gst-launch-1.0 not installed.", None

    dst = Path(out_path) if out_path else LIVE_FRAME_PATH
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp" + dst.suffix)
    enc = "pngenc" if dst.suffix.lower() == ".png" else "jpegenc quality=88"

    conn = None
    pw_fd = None
    try:
        conn, pw_fd, node_id, _size = _open_screencast_session(timeout=timeout)
        fd_num = pw_fd.fileno()
        os.set_inheritable(fd_num, True)
        cmd = [
            "gst-launch-1.0", "-q",
            "pipewiresrc", f"fd={fd_num}", f"path={node_id}", "num-buffers=2",
            "!", "videoconvert",
            "!", *enc.split(),
            "!", "multifilesink", f"location={tmp}",
        ]
        proc = subprocess.run(
            cmd,
            pass_fds=(fd_num,),
            capture_output=True, text=True, timeout=15,
            env=_ensure_gui_env(),
        )
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1000:
            err = (proc.stderr or proc.stdout or "no frame captured").strip()[:240]
            return False, f"GStreamer capture failed: {err}", None
        os.replace(tmp, dst)
        return True, f"Captured live desktop screen ({dst}).", dst
    except Exception as exc:
        return False, f"ScreenCast capture failed: {exc}", None
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        try:
            if pw_fd is not None:
                pw_fd.close()
        except Exception:
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def run_live_stream_daemon(fps: float = 2.0, stop_event: threading.Event | None = None) -> None:
    """Keep a persistent GNOME Wayland ScreenCast stream updating LIVE_FRAME_PATH in RAM."""
    import sys

    consecutive_failures = 0
    while stop_event is None or not stop_event.is_set():
        conn = None
        pw_fd = None
        proc = None
        cancelled = False
        stable = False
        stream_started_at = 0.0
        try:
            print("[jarvis-screen] Opening GNOME Wayland ScreenCast session...", file=sys.stderr, flush=True)
            conn, pw_fd, node_id, size = _open_screencast_session(timeout=180.0)
            stream_started_at = time.monotonic()
            print(f"[jarvis-screen] Stream active: node={node_id} size={size} -> {LIVE_FRAME_PATH}", file=sys.stderr, flush=True)
            fd_num = pw_fd.fileno()
            os.set_inheritable(fd_num, True)
            rate_num = max(1, int(round(fps)))
            cmd = [
                "gst-launch-1.0", "-q",
                "pipewiresrc", f"fd={fd_num}", f"path={node_id}", "do-timestamp=true",
                "!", "videorate",
                "!", f"video/x-raw,framerate={rate_num}/1",
                "!", "videoconvert",
                "!", "jpegenc", "quality=85",
                "!", "multifilesink", f"location={LIVE_FRAME_PATH}", "max-files=1",
            ]
            proc = subprocess.Popen(
                cmd,
                pass_fds=(fd_num,),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                env=_ensure_gui_env(),
            )
            while proc.poll() is None:
                if stop_event is not None and stop_event.is_set():
                    proc.terminate()
                    break
                time.sleep(0.5)
            stable = time.monotonic() - stream_started_at >= 30.0
            err_tail = (proc.stderr.read() if proc.stderr else "").strip()
            print(f"[jarvis-screen] GStreamer exited rc={proc.returncode}: {err_tail[:240]}", file=sys.stderr, flush=True)
        except Exception as exc:
            msg = str(exc)
            print(f"[jarvis-screen] Session error: {msg}", file=sys.stderr, flush=True)
            lower = msg.lower()
            # A missing portal is permanent: retrying every few seconds hammers
            # the compositor and can freeze the whole desktop. Exit cleanly and
            # let the session start the daemon once the portal is available.
            if any(token in lower for token in (
                "no such interface", "service unknown", "not available",
                "not supported", "unknown method", "object does not exist",
            )):
                print("[jarvis-screen] ScreenCast portal unavailable; stopping live stream.", file=sys.stderr, flush=True)
                break
            if "cancelled" in lower or "refused" in lower or "timed out" in lower:
                cancelled = True
            consecutive_failures += 1
        finally:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for obj in (pw_fd, conn):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:
                    pass
        if stop_event is not None and stop_event.is_set():
            break
        if stable:
            consecutive_failures = 0
        # Back off exponentially on repeated failures instead of hammering the
        # portal every 5 seconds (which can stall GNOME/Wayland).
        delay = 60.0 if cancelled else min(120.0, 5.0 * (2 ** min(consecutive_failures, 5)))
        time.sleep(delay)


def annotate_grid(src_path: Path, dst_path: Path | None = None) -> Path:
    """Overlay a clean (x, y) pixel coordinate grid onto a screenshot copy."""
    from PIL import Image, ImageDraw

    im = Image.open(src_path).convert("RGBA")
    w, h = im.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    step_x = 160
    step_y = 120
    for x in range(step_x, w, step_x):
        draw.line([(x, 0), (x, h)], fill=(0, 220, 255, 75), width=1)
        draw.rectangle([(x + 2, 2), (x + 42, 16)], fill=(0, 0, 0, 160))
        draw.text((x + 4, 3), str(x), fill=(0, 255, 255, 240))
    for y in range(step_y, h, step_y):
        draw.line([(0, y), (w, y)], fill=(0, 220, 255, 75), width=1)
        draw.rectangle([(2, y + 2), (42, y + 16)], fill=(0, 0, 0, 160))
        draw.text((4, y + 3), str(y), fill=(0, 255, 255, 240))

    out = Image.alpha_composite(im, overlay).convert("RGB")
    target = Path(dst_path) if dst_path else src_path.with_name(src_path.stem + "_grid.jpg")
    out.save(target, quality=88)
    return target


def capture_screen(
    *,
    grid: bool = False,
    out_path: Path | None = None,
    allow_prompt: bool = True,
) -> tuple[bool, str, Path | None]:
    """Return the latest live desktop screenshot (live daemon -> ScreenCast -> Portal Screenshot)."""
    fresh = live_frame_fresh(max_age=4.0)
    if fresh is not None:
        src = fresh
        if out_path and Path(out_path) != fresh:
            shutil.copy2(fresh, out_path)
            src = Path(out_path)
        if grid:
            src = annotate_grid(src)
        return True, f"Grabbed live desktop frame ({src}).", src

    # Only call ScreenCast silently if we already have a token, or if interactive approval is allowed
    if load_restore_token() or allow_prompt:
        ok, msg, path = capture_screencast_frame(out_path=out_path, timeout=45.0 if allow_prompt else 12.0)
        if ok and path:
            if grid:
                path = annotate_grid(path)
            return True, msg, path

    # Fallback to XDG Screenshot portal
    ok, msg, path = screen_actions.capture(interactive=False, keep=False)
    if ok and path:
        if grid:
            path = annotate_grid(path)
        return True, msg, path
    return False, (
        "Live screen capture is not authorized yet. Click 'Share' once when the GNOME "
        "Screen Share popup appears so Jarvis can remember permission permanently."
    ), None


def see_screen(
    question: str = "",
    *,
    grid: bool = False,
    model: str = DEFAULT_VISION_MODEL,
) -> tuple[bool, str, Path | None]:
    """Capture the live GNOME Wayland desktop and analyze it with local vision AI."""
    ok, msg, path = capture_screen(grid=grid, allow_prompt=True)
    if not ok or not path or not path.exists():
        return False, msg, None

    # Resize down slightly for fast vision inference while keeping icons & labels sharp
    from PIL import Image
    import io

    im = Image.open(path).convert("RGB")
    w, h = im.size
    max_w = 1280
    if w > max_w:
        nh = int(h * (max_w / w))
        im = im.resize((max_w, nh), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=84)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    prompt = (question or "").strip() or (
        "Describe clearly what is currently visible on this Linux GNOME desktop screen "
        "(open windows, visible apps, icons, dock items, and any main text or content)."
    )
    if grid:
        prompt += (
            f"\nThe screen resolution is {w}x{h} and cyan pixel coordinate grid lines are drawn "
            "every 160px horizontally and 120px vertically. Give exact (x, y) pixel coordinates "
            "for any clickable icons, buttons, or items relevant to the question."
        )

    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are Jarvis RK 800 looking live at the user's GNOME Wayland desktop screen. "
                    "Answer accurately and concisely based ONLY on what is visibly shown in the screenshot. "
                    "Reply in the same language as the user's question (Arabic if asked in Arabic, English if English)."
                ),
            },
            {
                "role": "user",
                "content": prompt,
                "images": [b64],
            },
        ],
    }
    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = ((data.get("message") or {}).get("content") or "").strip()
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL | re.IGNORECASE).strip()
        if not content:
            return False, "Vision model returned an empty description.", path
        return True, content, path
    except Exception as exc:
        return False, f"Vision analysis failed ({model}): {exc}", path


def _locate_visual_gemini(b64: str, w: int, h: int, target_clean: str) -> dict | None:
    """Fast (~1s) high-accuracy visual target locator via Google Gemini Flash Vision (free tier)."""
    try:
        from .. import stt as _stt_mod
        key = _stt_mod._gemini_key()
    except Exception:
        key = ""
    if not key:
        return None
    prompt = (
        f"Look closely at this {w}x{h} Linux GNOME desktop screenshot (including top bar, open windows, and bottom dock icons).\n"
        f'Locate the exact target matching: "{target_clean}".\n'
        "Return ONLY valid JSON on one single line with normalized 0-1000 box [ymin, xmin, ymax, xmax] AND center (x, y) in "
        f"{w}x{h} pixel coordinates:\n"
        '{"found": true, "box_2d": [ymin, xmin, ymax, xmax], "x": 123, "y": 456, "label": "short name"}\n'
        'If it is not visible anywhere on screen, reply: {"found": false, "x": 0, "y": 0, "label": ""}'
    )
    payload = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": "image/jpeg", "data": b64}},
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 128},
    }).encode("utf-8")
    for model in ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            raw = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
            m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
            if not m:
                continue
            parsed = json.loads(m.group(0))
            if isinstance(parsed.get("box_2d"), list) and len(parsed["box_2d"]) == 4:
                ymin, xmin, ymax, xmax = [float(v) for v in parsed["box_2d"]]
                parsed["x"] = int(round(((xmin + xmax) * 0.5) * w / 1000.0))
                parsed["y"] = int(round(((ymin + ymax) * 0.5) * h / 1000.0))
            parsed["_backend"] = model
            return parsed
        except Exception:
            continue
    return None


def find_and_click_visual(
    target: str,
    *,
    clicks: int = 1,
    button: str = "left",
    model: str = DEFAULT_VISION_MODEL,
) -> tuple[bool, str]:
    """Read the LIVE PipeWire Wayland screen stream, locate a visual target by description
    (e.g. 'the yellow icon' / 'البرنامج الذي لونه أصفر') via fast Gemini Flash Vision
    (~1s, zero local GPU freeze) with local Ollama fallback, glide the smooth Wayland mouse +
    Virtual AI Cursor straight onto it, and click it!
    """
    from PIL import Image
    import io
    from .. import vcursor_client

    target_clean = (target or "").strip()
    if not target_clean:
        return False, "No visual target description provided."

    ok, msg, path = capture_screen(grid=False, allow_prompt=False)
    if not ok or not path or not path.exists():
        return False, f"Live Wayland stream unavailable: {msg}"

    im = Image.open(path).convert("RGB")
    w, h = im.size
    max_w = 1280
    if w > max_w:
        nh = int(h * (max_w / w))
        im_small = im.resize((max_w, nh), Image.Resampling.LANCZOS)
    else:
        im_small = im
    buf = io.BytesIO()
    im_small.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    vcursor_client.point(w // 2, h // 2, f"Scanning for {target_clean[:24]}…", mode="look", ripple=True)

    # Fast cloud vision primary (~1s, razor-sharp bounding box, zero GPU stall)
    parsed = _locate_visual_gemini(b64, w, h, target_clean)

    # Offline fallback to local Ollama vision model with gridded screenshot
    if parsed is None:
        ok_g, _, path_g = capture_screen(grid=True, allow_prompt=False)
        b64_g = b64
        if ok_g and path_g and path_g.exists():
            im_g = Image.open(path_g).convert("RGB")
            if im_g.size[0] > max_w:
                im_g = im_g.resize((max_w, int(im_g.size[1] * (max_w / im_g.size[0]))), Image.Resampling.LANCZOS)
            buf_g = io.BytesIO()
            im_g.save(buf_g, format="JPEG", quality=85)
            b64_g = base64.b64encode(buf_g.getvalue()).decode("ascii")
        prompt = (
            f"Look closely at this {w}x{h} Linux GNOME desktop live frame with cyan pixel coordinate grid lines "
            "(every 160px on X, every 120px on Y, including the bottom dock icons, top bar, and open windows).\n"
            f'Locate the EXACT center (x, y) pixel coordinates in {w}x{h} space for: "{target_clean}".\n'
            "Respond ONLY with valid JSON on one line, no extra text:\n"
            '{"found": true, "x": 123, "y": 456, "label": "short name of what you found"}\n'
            'If it is truly not visible anywhere on screen, reply: {"found": false, "x": 0, "y": 0, "label": ""}'
        )
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "messages": [
                {"role": "system", "content": "You return strictly valid JSON pixel coordinates on a 1920x1080 desktop grid."},
                {"role": "user", "content": prompt, "images": [b64_g]},
            ],
        }
        try:
            req = urllib.request.Request(
                f"{OLLAMA_URL}/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"content-type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw = ((data.get("message") or {}).get("content") or "").strip()
            raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
            m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
            if not m:
                return False, f"Vision model did not return coordinates for '{target_clean}'."
            parsed = json.loads(m.group(0))
            parsed["_backend"] = model
        except Exception as exc:
            return False, f"Visual click failed: {exc}"

    try:
        if not parsed.get("found"):
            return False, f"Could not see '{target_clean}' on the live desktop right now."
        tx = max(2, min(w - 3, int(round(float(parsed.get("x", 0))))))
        ty = max(2, min(h - 3, int(round(float(parsed.get("y", 0))))))
        lbl = str(parsed.get("label") or target_clean)[:32]
        backend = str(parsed.get("_backend") or "vision")
        vcursor_client.point(tx, ty, f"Clicking {lbl}", mode="click", ripple=True, ttl_ms=7000)
        cx, cy = get_input().click(tx, ty, button=button, clicks=clicks, smooth=True)
        return True, f"Found '{lbl}' ({backend}) and clicked ({cx}, {cy})."
    except Exception as exc:
        return False, f"Visual click failed: {exc}"


# ---------------------------------------------------------------------------
# Native kernel-level GNOME Wayland input via /dev/uinput (evdev)
# ---------------------------------------------------------------------------

def display_layout() -> tuple[int, int, int, int, int, int]:
    """Return (primary_x, primary_y, primary_w, primary_h, total_w, total_h) from Mutter DisplayConfig.

    GNOME Wayland maps /dev/uinput EV_ABS [0..max] across the ENTIRE combined logical
    desktop bounding box (all monitors), not just the primary monitor!
    """
    try:
        from jeepney import DBusAddress, new_method_call
        from jeepney.io.blocking import open_dbus_connection

        env = _ensure_gui_env()
        for k in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
            if k in env and not os.environ.get(k):
                os.environ[k] = env[k]
        conn = open_dbus_connection(bus="SESSION")
        try:
            addr = DBusAddress(
                "/org/gnome/Mutter/DisplayConfig",
                bus_name="org.gnome.Mutter.DisplayConfig",
                interface="org.gnome.Mutter.DisplayConfig",
            )
            reply = conn.send_and_get_reply(new_method_call(addr, "GetCurrentState"))
            _serial, monitors, logical_monitors, _props = reply.body
        finally:
            conn.close()

        mode_sizes: dict[str, tuple[int, int]] = {}
        for mon_spec, modes, _mprops in monitors:
            connector = mon_spec[0]
            for mode in modes:
                # mode = (id, width, height, refresh, preferred_scale, supported_scales, props)
                mprops = mode[6] or {}
                is_cur = mprops.get("is-current")
                if isinstance(is_cur, tuple):
                    is_cur = is_cur[1]
                if is_cur:
                    mode_sizes[connector] = (int(mode[1]), int(mode[2]))
                    break

        max_x, max_y = 0, 0
        prim = None
        for lm in logical_monitors:
            # lm = (x, y, scale, transform, is_primary, [(connector, ...)], props)
            lx, ly, scale, transform, is_primary, mons, _lprops = lm
            scale = float(scale) or 1.0
            mw, mh = 1920, 1080
            if mons:
                mw, mh = mode_sizes.get(mons[0][0], (1920, 1080))
            if transform in (1, 3, 5, 7):
                mw, mh = mh, mw
            lw = int(round(mw / scale))
            lh = int(round(mh / scale))
            max_x = max(max_x, int(lx) + lw)
            max_y = max(max_y, int(ly) + lh)
            if is_primary or prim is None:
                prim = (int(lx), int(ly), lw, lh)
        if prim and max_x > 0 and max_y > 0:
            return prim[0], prim[1], prim[2], prim[3], max_x, max_y
    except Exception:
        pass
    w, h = screen_size()
    return 0, 0, w, h, w, h


class WaylandInput:
    """Virtual absolute pointer + keyboard over /dev/uinput (works across all Wayland windows)."""

    _KEY_ALIASES: dict[str, str] = {
        "ctrl": "KEY_LEFTCTRL",
        "control": "KEY_LEFTCTRL",
        "alt": "KEY_LEFTALT",
        "shift": "KEY_LEFTSHIFT",
        "super": "KEY_LEFTMETA",
        "meta": "KEY_LEFTMETA",
        "win": "KEY_LEFTMETA",
        "enter": "KEY_ENTER",
        "return": "KEY_ENTER",
        "esc": "KEY_ESC",
        "escape": "KEY_ESC",
        "tab": "KEY_TAB",
        "space": "KEY_SPACE",
        "backspace": "KEY_BACKSPACE",
        "delete": "KEY_DELETE",
        "del": "KEY_DELETE",
        "up": "KEY_UP",
        "down": "KEY_DOWN",
        "left": "KEY_LEFT",
        "right": "KEY_RIGHT",
        "home": "KEY_HOME",
        "end": "KEY_END",
        "pageup": "KEY_PAGEUP",
        "pagedown": "KEY_PAGEDOWN",
    }

    _CHAR_MAP: dict[str, tuple[str, bool]] = {
        " ": ("KEY_SPACE", False),
        "\n": ("KEY_ENTER", False),
        "\t": ("KEY_TAB", False),
        "-": ("KEY_MINUS", False),
        "_": ("KEY_MINUS", True),
        "=": ("KEY_EQUAL", False),
        "+": ("KEY_EQUAL", True),
        "[": ("KEY_LEFTBRACE", False),
        "{": ("KEY_LEFTBRACE", True),
        "]": ("KEY_RIGHTBRACE", False),
        "}": ("KEY_RIGHTBRACE", True),
        "\\": ("KEY_BACKSLASH", False),
        "|": ("KEY_BACKSLASH", True),
        ";": ("KEY_SEMICOLON", False),
        ":": ("KEY_SEMICOLON", True),
        "'": ("KEY_APOSTROPHE", False),
        '"': ("KEY_APOSTROPHE", True),
        "`": ("KEY_GRAVE", False),
        "~": ("KEY_GRAVE", True),
        ",": ("KEY_COMMA", False),
        "<": ("KEY_COMMA", True),
        ".": ("KEY_DOT", False),
        ">": ("KEY_DOT", True),
        "/": ("KEY_SLASH", False),
        "?": ("KEY_SLASH", True),
        "!": ("KEY_1", True),
        "@": ("KEY_2", True),
        "#": ("KEY_3", True),
        "$": ("KEY_4", True),
        "%": ("KEY_5", True),
        "^": ("KEY_6", True),
        "&": ("KEY_7", True),
        "*": ("KEY_8", True),
        "(": ("KEY_9", True),
        ")": ("KEY_0", True),
    }

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ui = None
        self._px, self._py, self._w, self._h, self._total_w, self._total_h = display_layout()
        self._cur_x = self._w // 2
        self._cur_y = self._h // 2

    def _ensure(self):
        if self._ui is not None:
            return self._ui
        from evdev import AbsInfo, UInput, ecodes as e

        self._px, self._py, self._w, self._h, self._total_w, self._total_h = display_layout()
        keys = [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE]
        # Register standard keyboard keys 1..127
        for code in range(1, 128):
            if code in e.KEY:
                keys.append(code)
        cap = {
            e.EV_KEY: keys,
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(value=self._px + self._cur_x, min=0, max=max(1, self._total_w - 1), fuzz=0, flat=0, resolution=0)),
                (e.ABS_Y, AbsInfo(value=self._py + self._cur_y, min=0, max=max(1, self._total_h - 1), fuzz=0, flat=0, resolution=0)),
            ],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
        }
        self._ui = UInput(cap, name="jarvis-rk800-desktop-input")
        # Brief settle so Mutter registers the new virtual input device
        time.sleep(0.18)
        return self._ui

    def close(self) -> None:
        with self._lock:
            if self._ui is not None:
                try:
                    self._ui.close()
                except Exception:
                    pass
                self._ui = None

    def _clamp(self, x: int, y: int) -> tuple[int, int]:
        return max(0, min(self._w - 1, int(x))), max(0, min(self._h - 1, int(y)))

    def _write_abs(self, ui, x: int, y: int) -> None:
        from evdev import ecodes as e

        ui.write(e.EV_ABS, e.ABS_X, max(0, min(self._total_w - 1, self._px + x)))
        ui.write(e.EV_ABS, e.ABS_Y, max(0, min(self._total_h - 1, self._py + y)))
        ui.syn()

    def _glide_locked(self, ui, tx: int, ty: int, *, smooth: bool = True, duration: float | None = None) -> tuple[int, int]:
        """Smoothly glide the real Wayland pointer along a natural human ease-in-out curve."""
        import math

        ex, ey = self._clamp(tx, ty)
        sx, sy = self._cur_x, self._cur_y
        dist = math.hypot(ex - sx, ey - sy)

        if not smooth or dist < 12.0:
            self._write_abs(ui, ex, ey)
            self._cur_x, self._cur_y = ex, ey
            time.sleep(0.025)
            return ex, ey

        dur = duration if duration is not None else max(0.18, min(0.42, 0.14 + dist / 3600.0))
        steps = max(14, min(32, int(dur * 60)))
        dt = dur / steps

        mx = (sx + ex) * 0.5
        my = (sy + ey) * 0.5
        arc = min(40.0, dist * 0.07)
        nx = -(ey - sy) / dist
        ny = (ex - sx) / dist
        cx_ctrl = mx + nx * arc
        cy_ctrl = my + ny * arc

        for i in range(1, steps + 1):
            u = i / steps
            t = u * u * (3.0 - 2.0 * u)
            inv = 1.0 - t
            px = inv * inv * sx + 2.0 * inv * t * cx_ctrl + t * t * ex
            py = inv * inv * sy + 2.0 * inv * t * cy_ctrl + t * t * ey
            ix, iy = self._clamp(int(round(px)), int(round(py)))
            self._write_abs(ui, ix, iy)
            time.sleep(dt)

        self._cur_x, self._cur_y = ex, ey
        return ex, ey

    def move(self, x: int, y: int, *, smooth: bool = True) -> tuple[int, int]:
        with self._lock:
            ui = self._ensure()
            return self._glide_locked(ui, x, y, smooth=smooth)

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1, *, smooth: bool = True) -> tuple[int, int]:
        from evdev import ecodes as e

        btn_map = {"left": e.BTN_LEFT, "right": e.BTN_RIGHT, "middle": e.BTN_MIDDLE}
        btn = btn_map.get(button.lower(), e.BTN_LEFT)
        with self._lock:
            ui = self._ensure()
            cx, cy = self._glide_locked(ui, x, y, smooth=smooth)
            time.sleep(0.05)
            for i in range(max(1, int(clicks))):
                ui.write(e.EV_KEY, btn, 1)
                ui.syn()
                time.sleep(0.045)
                ui.write(e.EV_KEY, btn, 0)
                ui.syn()
                if i + 1 < clicks:
                    time.sleep(0.08)
            return cx, cy

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 18) -> None:
        from evdev import ecodes as e

        with self._lock:
            ui = self._ensure()
            sx, sy = self._glide_locked(ui, x1, y1, smooth=True)
            ex, ey = self._clamp(x2, y2)
            time.sleep(0.05)
            ui.write(e.EV_KEY, e.BTN_LEFT, 1)
            ui.syn()
            for i in range(1, max(4, steps) + 1):
                u = i / steps
                t = u * u * (3.0 - 2.0 * u)
                px = int(sx + (ex - sx) * t)
                py = int(sy + (ey - sy) * t)
                ui.write(e.EV_ABS, e.ABS_X, px)
                ui.write(e.EV_ABS, e.ABS_Y, py)
                ui.syn()
                time.sleep(0.016)
            ui.write(e.EV_KEY, e.BTN_LEFT, 0)
            ui.syn()
            self._cur_x, self._cur_y = ex, ey

    def scroll(self, delta: int, x: int | None = None, y: int | None = None) -> None:
        from evdev import ecodes as e

        with self._lock:
            ui = self._ensure()
            if x is not None and y is not None:
                self._glide_locked(ui, x, y, smooth=True)
                time.sleep(0.04)
            step = 1 if delta > 0 else -1
            for _ in range(min(30, abs(int(delta)))):
                ui.write(e.EV_REL, e.REL_WHEEL, step)
                ui.syn()
                time.sleep(0.025)

    def _resolve_keycode(self, name: str) -> int:
        from evdev import ecodes as e

        k = name.strip().lower()
        if k in self._KEY_ALIASES:
            return getattr(e, self._KEY_ALIASES[k])
        if len(k) == 1 and k.isalnum():
            return getattr(e, f"KEY_{k.upper()}")
        cand = k.upper() if k.upper().startswith("KEY_") else f"KEY_{k.upper()}"
        if hasattr(e, cand):
            return getattr(e, cand)
        raise ValueError(f"Unknown key: {name}")

    def hotkey(self, combo: str) -> None:
        from evdev import ecodes as e

        parts = [p.strip() for p in re.split(r"[+\s]+", combo.strip()) if p.strip()]
        codes = [self._resolve_keycode(p) for p in parts]
        with self._lock:
            ui = self._ensure()
            for c in codes:
                ui.write(e.EV_KEY, c, 1)
                ui.syn()
                time.sleep(0.025)
            for c in reversed(codes):
                ui.write(e.EV_KEY, c, 0)
                ui.syn()
                time.sleep(0.025)

    def type_text(self, text: str) -> None:
        from evdev import ecodes as e

        if not text:
            return
        # If text contains non-ASCII (e.g. Arabic), use wl-copy + Ctrl+V seamlessly
        if any(ord(ch) > 127 for ch in text):
            if shutil.which("wl-copy"):
                subprocess.run(
                    ["wl-copy"], input=text.encode("utf-8"),
                    timeout=3, check=False, env=_ensure_gui_env(),
                )
                time.sleep(0.05)
                self.hotkey("Ctrl+v")
                return
        with self._lock:
            ui = self._ensure()
            for ch in text:
                if ch in self._CHAR_MAP:
                    kname, shift = self._CHAR_MAP[ch]
                elif ch.isalnum():
                    kname = f"KEY_{ch.upper()}"
                    shift = ch.isupper()
                else:
                    continue
                code = getattr(e, kname, None)
                if code is None:
                    continue
                if shift:
                    ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 1)
                    ui.syn()
                ui.write(e.EV_KEY, code, 1)
                ui.syn()
                time.sleep(0.012)
                ui.write(e.EV_KEY, code, 0)
                ui.syn()
                if shift:
                    ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 0)
                    ui.syn()
                time.sleep(0.012)


_INPUT_SINGLETON: WaylandInput | None = None


def get_input() -> WaylandInput:
    global _INPUT_SINGLETON
    if _INPUT_SINGLETON is None:
        _INPUT_SINGLETON = WaylandInput()
    return _INPUT_SINGLETON


# ---------------------------------------------------------------------------
# App listing / fuzzy opening & Telegram screenshot helper
# ---------------------------------------------------------------------------

def open_app_fuzzy(name: str) -> tuple[bool, str]:
    """Open any installed desktop/Flatpak app with fuzzy typo matching (e.g. 'Streamio' -> Stremio)."""
    ok, msg, entry = app_actions.launch(name)
    if ok:
        return True, f"{msg} (desktop_id={entry.desktop_id if entry else 'default'})"
    # Offer close matches so an agent or user sees what's installed
    matches = app_actions.search(name, limit=5)
    if matches:
        best_score, best = matches[0]
        if best_score >= 0.58:
            ok2, msg2, _ = app_actions.launch(best.desktop_id)
            if ok2:
                return True, f"{msg2} (matched '{name}' -> {best.name}, id={best.desktop_id})"
        hints = ", ".join(f"{e.name} ({e.desktop_id})" for _, e in matches)
        return False, f"{msg} Closest installed apps: {hints}"
    return False, msg


def send_telegram_photo(image_path: Path | str, caption: str = "", *, as_document: bool = False) -> tuple[bool, str]:
    """Send any local photo/screenshot or image URL straight to the user's Telegram chat."""
    from . import telegram_media

    ok, msg, _meta = telegram_media.send_photo(image_path, caption=caption, as_document=as_document)
    return ok, msg


def send_telegram_video(
    video_path: Path | str,
    caption: str = "",
    *,
    as_document: bool = False,
    auto_compress: bool = True,
) -> tuple[bool, str]:
    """Send any local video or video URL straight to the user's Telegram chat with cover thumbnail & streaming."""
    from . import telegram_media

    ok, msg, _meta = telegram_media.send_video(
        video_path, caption=caption, as_document=as_document, auto_compress=auto_compress
    )
    return ok, msg


def send_telegram_media(
    paths: str | Path | list[str],
    caption: str = "",
    *,
    kind: str = "auto",
    as_document: bool = False,
    auto_compress: bool = True,
) -> tuple[bool, str, list[dict]]:
    """Send one or more photos, videos, audio clips, or files to the user's Telegram chat."""
    from . import telegram_media

    return telegram_media.send_media(
        paths, caption=caption, kind=kind, as_document=as_document, auto_compress=auto_compress
    )
