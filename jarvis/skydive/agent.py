"""Core Laya System-1 + computer-use-linux + Tine + Vision agent for Jarvis Skydive.

Portable and zero-PII: resolves host binaries dynamically via PATH / ~/.local/bin
and communicates with tine-inputd directly over its Unix socket without scratch imports.
"""
from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

try:
    from PIL import Image
except Exception:  # pragma: no cover - optional on minimal hosts
    Image = None  # type: ignore[assignment]

SKYDIVE_VERSION = "1.0.0"


def _find_bin(env_key: str, name: str) -> str:
    override = (os.environ.get(env_key) or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which(name)
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / name
    if candidate.is_file():
        return str(candidate)
    return name


TINE_BIN = _find_bin("TINE_BIN", "tine")
CUL_BIN = _find_bin("CUL_BIN", "computer-use-linux")
SPEECH_PROXY = os.environ.get("SKYDIVE_PROXY_URL", "http://127.0.0.1:8178/v1").rstrip("/")
OLLAMA_BASE = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
CLOUD_MODEL = os.environ.get("SKYDIVE_CLOUD_MODEL", "gemini-3.1-flash-lite")
LOCAL_VL_MODEL = os.environ.get("SKYDIVE_LOCAL_VL_MODEL", "qwen3-vl:2b")

SYSTEM_PROMPT = """You are Jarvis Skydive, an ultra-fast visual desktop agent on Linux GNOME Wayland (1920x1080 screen).
You see the live screenshot AND open windows AND optional AT-SPI controls.
Reply ONLY with ONE valid JSON object (no markdown fences, no extra prose) choosing the NEXT single action:

Available actions:
1. {"action": "open_url", "url": "https://...", "say": "short note"}
   -> Opens URL inside the user's real existing Vivaldi browser (fast & clean!).
2. {"action": "open_app", "app": "infinipaint"|"gimp"|"vivaldi"|"files"|"terminal"|"settings"|"obsidian", "say": "short note"}
   -> Launches a desktop app (use "infinipaint" for drawing/painting requests!).
3. {"action": "focus_window", "title": "substring", "say": "short note"}
4. {"action": "click", "x": 960, "y": 540, "double": false, "say": "short note"}
   -> Coordinates are in FULL 1920x1080 physical pixels!
5. {"action": "drag", "x1": 500, "y1": 500, "x2": 900, "y2": 500, "steps": 24, "say": "short note"}
6. {"action": "draw_shape", "shape": "circle"|"rect"|"triangle"|"star"|"heart"|"house"|"line", "cx": 960, "cy": 540, "size": 180, "say": "short note"}
   -> Smoothly draws a crisp shape with mouse-down -> path -> mouse-up inside the active canvas/paint app!
7. {"action": "draw_path", "points": [[x,y], [x,y], ...], "say": "short note"}
   -> Smoothly traces a custom multi-point freehand stroke (up to 64 points) in 1920x1080 pixels!
8. {"action": "type", "text": "hello", "press_enter": false, "say": "short note"}
9. {"action": "key", "combo": "Return"|"ctrl+l"|"ctrl+t"|"Escape"|"Page_Down"|"space", "say": "short note"}
10. {"action": "scroll", "direction": "down"|"up", "say": "short note"}
11. {"action": "done", "reply": "Concise final answer in the SAME language as the user (Arabic or English)."}

Rules:
- For web searches, prefer `open_url` with a direct search URL like `https://www.google.com/search?q=...` — it opens instantly in Vivaldi. Then take one more look only if the user asked to read results.
- For drawing requests ("ارسم دائرة / نجمة / قلب / بيت / sketch"):
  - First make sure a drawing canvas (`Infinipaint` or `GIMP`) is open and focused! If not open, call `open_app` with `"infinipaint"` first.
  - Then use `draw_shape` or `draw_path` centered inside the visible blank canvas area!
- Never guess facts you didn't see on screen. After completing the request, call `done` with a crisp reply matching the user's language."""

CHAT_SYSTEM_PROMPT = (
    "You are Jarvis Skydive, a crisp, helpful bilingual (Arabic & English) Linux desktop companion. "
    "Answer concisely in 1-3 short sentences using the same language as the user."
)

# Secondary-action terms that mean "don't short-circuit, inspect the screen in the VLM loop".
_NEEDS_FOLLOWUP_RE = re.compile(
    r"(?i)\b(read|tell\s+me|summariz|compare|click|cheapest|lowest|under|price|results?|"
    r"explain|what\s+does|screenshot|screen)\b|"
    r"(اقرأ|اقرا|لخص|قارن|اضغط|انقر|ارخص|أرخص|اقل\s+من|أقل\s+من|سعر|سعرها|نتائج|خبرني|قل\s+لي|احكي\s+لي|شو\s+طلع|الشاشة)"
)

_URL_RE = re.compile(r"(https?://[^\s<>\"']+)", re.I)

_YT_SEARCH_RE = re.compile(
    r"(?i)(?:(?:افتح\s+)?(?:يوتيوب|youtube)\s*(?:و\s*)?(?:ابحث|دور(?:\s*لي)?|search)?\s*(?:عن|على|for)?\s+(.+))"
    r"|(?:(?:ابحث|دور(?:\s*لي)?|search)\s+(?:في|على|in|on)\s+(?:يوتيوب|youtube)\s+(?:عن|على|for)?\s+(.+))"
)

_WEB_SEARCH_RE = re.compile(
    r"(?i)(?:(?:افتح\s+(?:فيفالدي|المتصفح|جوجل|غوغل|vivaldi|browser|google)\s*(?:و\s*)?)?"
    r"(?:ابحث|دور\s+لي|دورلي|دور)\s+(?:في\s+(?:فيفالدي|جوجل|غوغل|النت)\s+)?(?:عن|على)\s+(.+))"
    r"|(?:(?:open\s+(?:vivaldi|browser|google)\s+(?:and\s+)?)?(?:search(?:\s+google)?(?:\s+for)?|google)\s+(.+))"
)

_APP_ALIASES: list[tuple[re.Pattern[str], str, str, list[str]]] = [
    (re.compile(r"(?i)\b(infinipaint|paint|draw)\b|(انفيني\s*بينت|الرسام|رسام|برنامج\s+الرسم)"), "infinipaint", "Infinipaint", ["flatpak", "run", "com.infinipaint.infinipaint"]),
    (re.compile(r"(?i)\bgimp\b|(جيمب)"), "gimp", "GIMP", ["flatpak", "run", "org.gimp.GIMP"]),
    (re.compile(r"(?i)\b(vivaldi|browser)\b|(فيفالدي|المتصفح)"), "vivaldi", "Vivaldi", ["flatpak", "run", "com.vivaldi.Vivaldi"]),
    (re.compile(r"(?i)\b(files?|nautilus)\b|(الملفات|مدير\s+الملفات)"), "files", "Files", ["nautilus"]),
    (re.compile(r"(?i)\b(terminal|ptyxis|console)\b|(الطرفية|تيرمنال|ترمينال)"), "terminal", "Terminal", ["ptyxis"]),
    (re.compile(r"(?i)\b(settings?|preferences)\b|(الإعدادات|الاعدادات|ستينغز)"), "settings", "Settings", ["gnome-control-center"]),
    (re.compile(r"(?i)\bobsidian\b|(أوبسيديان|اوبسيديان)"), "obsidian", "Obsidian", ["flatpak", "run", "md.obsidian.Obsidian"]),
]

_OPEN_ONLY_PREFIX_RE = re.compile(r"(?i)^\s*(?:open|launch|start|افتح|شغل)\s+(.+?)\s*$")
_MULTI_STEP_RE = re.compile(r"(?i)\b(and|then|search|draw|click|type)\b|(\s+و(?:ابحث|دور|ارسم|اضغط|اكتب)|ثم|ابحث|ارسم|اضغط|اكتب)")

_DRAW_SHAPES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"(?i)\bstar\b|(نجمة|نجمه)"), "star", "نجمة"),
    (re.compile(r"(?i)\bheart\b|(قلب)"), "heart", "قلب"),
    (re.compile(r"(?i)\bcircle\b|(دائرة|دائره)"), "circle", "دائرة"),
    (re.compile(r"(?i)\bhouse\b|(بيت|منزل)"), "house", "بيت"),
    (re.compile(r"(?i)\btriangle\b|(مثلث)"), "triangle", "مثلث"),
    (re.compile(r"(?i)\bsquare\b|(مربع)"), "square", "مربع"),
    (re.compile(r"(?i)\brect(?:angle)?\b|(مستطيل)"), "rect", "مستطيل"),
    (re.compile(r"(?i)\bline\b|(خط)"), "line", "خط"),
]
_DRAW_VERB_RE = re.compile(r"(?i)\b(draw|sketch)\b|(ارسم|رسم)")


def _tine_socket_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "tine-input.sock" if runtime else Path("/tmp/tine-input.sock")


def _socket_roundtrip(sock_path: Path, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    raw = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall(raw)
        chunks: list[bytes] = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    line = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not line:
        return {"ok": False, "error": "empty reply from tine-inputd"}
    res = json.loads(line)
    return res if isinstance(res, dict) else {"ok": False, "error": str(res)}


def _send_tine_inputd(payload: dict[str, Any]) -> dict[str, Any]:
    sock_path = _tine_socket_path()
    try:
        return _socket_roundtrip(sock_path, payload)
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        # Auto-warm tine-inputd via CLI once, then retry the direct socket.
        try:
            subprocess.run(
                [TINE_BIN, "move", "960", "540"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
            time.sleep(0.15)
            return _socket_roundtrip(sock_path, payload)
        except Exception as exc:
            return {"ok": False, "error": f"tine-inputd unavailable: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def build_shape_points(shape: str, cx: int, cy: int, size: int) -> list[list[int]]:
    s = shape.strip().lower()
    r = max(24, min(420, int(size)))
    cx, cy = int(cx), int(cy)
    pts: list[list[int]] = []
    if s == "circle":
        for i in range(41):
            a = (2 * math.pi * i) / 40
            pts.append([int(round(cx + r * math.cos(a))), int(round(cy + r * math.sin(a)))])
    elif s in ("rect", "rectangle", "square"):
        h = int(r * 0.7) if s in ("rect", "rectangle") else r
        pts = [
            [cx - r, cy - h],
            [cx + r, cy - h],
            [cx + r, cy + h],
            [cx - r, cy + h],
            [cx - r, cy - h],
        ]
    elif s == "triangle":
        pts = [
            [cx, cy - r],
            [cx + r, cy + int(r * 0.85)],
            [cx - r, cy + int(r * 0.85)],
            [cx, cy - r],
        ]
    elif s == "star":
        for i in range(11):
            a = -math.pi / 2 + (math.pi * i) / 5
            rad = r if i % 2 == 0 else int(r * 0.42)
            pts.append([int(round(cx + rad * math.cos(a))), int(round(cy + rad * math.sin(a)))])
    elif s == "heart":
        for i in range(49):
            t = (2 * math.pi * i) / 48
            x = 16 * (math.sin(t) ** 3)
            y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
            scale = r / 17.0
            pts.append([int(round(cx + x * scale)), int(round(cy + y * scale))])
    elif s == "house":
        w = r
        h = int(r * 0.7)
        pts = [
            [cx - w, cy],
            [cx, cy - h],
            [cx + w, cy],
            [cx - w, cy],
            [cx - w, cy + h],
            [cx + w, cy + h],
            [cx + w, cy],
        ]
    else:  # line
        pts = [[cx - r, cy], [cx + r, cy]]
    return [[max(5, min(1915, x)), max(40, min(1040, y))] for x, y in pts]


def laya_check(text: str) -> dict[str, Any]:
    """Fast System-1 decision + risk gate (warm daemon IPC if running, else ~0.1 ms heuristic)."""
    try:
        from jarvis import ipc, paths

        sock = paths.socket_path()
        if sock.exists():
            conn = ipc.ClientConn(str(sock))
            try:
                if conn.connect(timeout=0.25):
                    reply = conn.request({"cmd": "decision_test", "text": text}, timeout=1.0)
                    if isinstance(reply, dict) and reply.get("ok"):
                        return reply
            finally:
                conn.close()
    except Exception:
        pass
    from jarvis.engine.laya_decision import heuristic_decide

    res = heuristic_decide(text)
    return {"ok": True, **res.as_dict()}


def list_windows() -> str:
    try:
        r = subprocess.run([TINE_BIN, "windows"], capture_output=True, text=True, timeout=3)
        return (r.stdout or "").strip()[:1200]
    except Exception as exc:
        return f"(windows unavailable: {exc})"


def list_atspi_apps() -> str:
    try:
        r = subprocess.run([CUL_BIN, "apps"], capture_output=True, text=True, timeout=2.5)
        if r.returncode == 0 and r.stdout:
            data = json.loads(r.stdout)
            names: list[str] = []
            for item in data[:16]:
                nm = str(item.get("name") or "").strip()
                if nm and nm not in names:
                    names.append(nm)
            return ", ".join(names)
    except Exception:
        pass
    return ""


def capture_screen_jpeg_b64(max_edge: int = 1152, quality: int = 72) -> str:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        png_path = tf.name
    try:
        r = subprocess.run([TINE_BIN, "screenshot", "-o", png_path], capture_output=True, text=True, timeout=6)
        if r.returncode != 0 or not Path(png_path).is_file():
            return ""
        if Image is None:
            return base64.b64encode(Path(png_path).read_bytes()).decode("ascii")
        img = Image.open(png_path).convert("RGB")
        w, h = img.size
        if max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=False)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    finally:
        Path(png_path).unlink(missing_ok=True)


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    else:
        s = raw.find("{")
        e = raw.rfind("}")
        if s != -1 and e != -1 and e > s:
            raw = raw[s : e + 1]
    return json.loads(raw)


def _open_url_in_vivaldi(url: str) -> None:
    subprocess.Popen(
        ["flatpak", "run", "com.vivaldi.Vivaldi", url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _launch_cmd_detached(cmd: list[str]) -> None:
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _wait_and_focus_window(substring: str, timeout_s: float = 4.0) -> bool:
    needle = substring.lower()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        wins = list_windows().lower()
        if needle in wins:
            subprocess.run([TINE_BIN, "focus", substring], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            return True
        time.sleep(0.25)
    return False


def _call_fast_chat(goal: str) -> tuple[str, float]:
    t0 = time.perf_counter()
    url = f"{SPEECH_PROXY}/chat/completions"
    payload = {
        "model": CLOUD_MODEL,
        "messages": [
            {"role": "system", "content": CHAT_SYSTEM_PROMPT},
            {"role": "user", "content": goal},
        ],
        "temperature": 0.3,
        "max_tokens": 220,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt_ms = (time.perf_counter() - t0) * 1000.0
    content = str(data["choices"][0]["message"].get("content") or "").strip()
    return content, dt_ms


def _is_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06ff" for ch in text)


def _try_laya_fast_path(
    goal: str,
    decision: dict[str, Any],
    emit: Callable[[str], None],
    *,
    mode: str,
    t_start: float,
) -> dict[str, Any] | None:
    """Execute deterministic System-1 routes in <150 ms without a VLM round-trip."""
    raw = (goal or "").strip()
    if not raw:
        return None
    route = str(decision.get("route") or "")
    needs_followup = bool(_NEEDS_FOLLOWUP_RE.search(raw))
    ar = _is_arabic(raw)

    # 1. Explicit URL -> instant Vivaldi open
    url_match = _URL_RE.search(raw)
    if url_match and not needs_followup:
        target_url = url_match.group(1).rstrip(".,;)»\"")
        emit("Laya Fast-Path: opening URL in Vivaldi...")
        _open_url_in_vivaldi(target_url)
        dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
        reply = f"تم فتح الرابط في فيفالدي: {target_url}" if ar else f"Opened in Vivaldi: {target_url}"
        return {
            "ok": True,
            "fast_path": True,
            "reply": reply,
            "steps": [f"fast open_url ({dt_ms:.0f} ms)"],
            "decision": {**decision, "route": "browser_action"},
            "mode": mode,
            "elapsed_ms": dt_ms,
        }

    # 2. YouTube search -> instant Vivaldi open
    if not needs_followup:
        yt_match = _YT_SEARCH_RE.search(raw)
        if yt_match:
            q = (yt_match.group(1) or yt_match.group(2) or "").strip()
            if q:
                target_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
                emit(f"Laya Fast-Path: YouTube search '{q}'...")
                _open_url_in_vivaldi(target_url)
                dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                reply = f"تم فتح البحث في يوتيوب عن: {q}" if ar else f"Opened YouTube search for: {q}"
                return {
                    "ok": True,
                    "fast_path": True,
                    "reply": reply,
                    "steps": [f"fast youtube_search: {q} ({dt_ms:.0f} ms)"],
                    "decision": {**decision, "route": "browser_action"},
                    "mode": mode,
                    "elapsed_ms": dt_ms,
                }

    # 3. Web / Vivaldi search -> instant Google search in Vivaldi
    if not needs_followup and (route == "browser_action" or _WEB_SEARCH_RE.search(raw)):
        ws_match = _WEB_SEARCH_RE.search(raw)
        if ws_match:
            q = (ws_match.group(1) or ws_match.group(2) or "").strip()
            if q:
                target_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q)}"
                emit(f"Laya Fast-Path: searching '{q}' in Vivaldi...")
                _open_url_in_vivaldi(target_url)
                dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                reply = f"تم فتح فيفالدي والبحث عن: {q}" if ar else f"Opened Vivaldi search for: {q}"
                return {
                    "ok": True,
                    "fast_path": True,
                    "reply": reply,
                    "steps": [f"fast open_url search: {q} ({dt_ms:.0f} ms)"],
                    "decision": {**decision, "route": "browser_action"},
                    "mode": mode,
                    "elapsed_ms": dt_ms,
                }

    # 4. Known shape drawing -> focus or launch Infinipaint, then draw smoothly
    if _DRAW_VERB_RE.search(raw) and not needs_followup:
        for pat, shape_key, shape_ar in _DRAW_SHAPES:
            if pat.search(raw):
                emit(f"Laya Fast-Path: drawing {shape_key}...")
                wins = list_windows().lower()
                canvas_name = None
                if "infinipaint" in wins:
                    canvas_name = "Infinipaint"
                elif "gimp" in wins:
                    canvas_name = "GIMP"
                steps: list[str] = []
                if canvas_name:
                    subprocess.run([TINE_BIN, "focus", canvas_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                    time.sleep(0.25)
                    steps.append(f"focus {canvas_name}")
                else:
                    emit("Laya Fast-Path: launching Infinipaint...")
                    _launch_cmd_detached(["flatpak", "run", "com.infinipaint.infinipaint"])
                    focused = _wait_and_focus_window("Infinipaint", timeout_s=4.0)
                    time.sleep(0.35 if focused else 0.6)
                    steps.append("launch Infinipaint")
                outcome = execute_action({"action": "draw_shape", "shape": shape_key, "cx": 960, "cy": 560, "size": 190})
                dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                steps.append(f"draw_shape: {outcome} ({dt_ms:.0f} ms)")
                try:
                    subprocess.run([TINE_BIN, "hide-cursor"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
                except Exception:
                    pass
                reply = f"تم رسم {shape_ar} على اللوحة." if ar else f"Drew a {shape_key} on the canvas."
                return {
                    "ok": True,
                    "fast_path": True,
                    "reply": reply,
                    "steps": steps,
                    "decision": {**decision, "route": "draw_shape"},
                    "mode": mode,
                    "elapsed_ms": dt_ms,
                }

    # 5. Single app launch (no secondary instruction)
    open_match = _OPEN_ONLY_PREFIX_RE.match(raw)
    if open_match and not _MULTI_STEP_RE.search(open_match.group(1)) and not needs_followup:
        target = open_match.group(1).strip()
        for pat, app_key, app_label, cmd in _APP_ALIASES:
            if pat.search(target):
                emit(f"Laya Fast-Path: launching {app_label}...")
                _launch_cmd_detached(cmd)
                dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                reply = f"تم فتح {app_label}." if ar else f"Launched {app_label}."
                return {
                    "ok": True,
                    "fast_path": True,
                    "reply": reply,
                    "steps": [f"fast open_app: {app_key} ({dt_ms:.0f} ms)"],
                    "decision": {**decision, "route": "open_app"},
                    "mode": mode,
                    "elapsed_ms": dt_ms,
                }

    # 6. Pure text chat (no screen/desktop/draw keywords) -> skip screenshot completely
    if route == "chat" and not needs_followup and not _DRAW_VERB_RE.search(raw):
        if mode == "omni":
            emit("Laya Fast-Path: local Qwen2.5-Omni-3B...")
            try:
                from ..engine import omni_local

                reply, llm_ms = omni_local.chat(
                    [
                        {"role": "system", "content": CHAT_SYSTEM_PROMPT},
                        {"role": "user", "content": raw},
                    ],
                    max_tokens=220,
                    auto_start=True,
                )
                if reply:
                    dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                    return {
                        "ok": True,
                        "fast_path": True,
                        "reply": reply,
                        "steps": [f"omni chat ({llm_ms:.0f} ms)"],
                        "decision": decision,
                        "mode": mode,
                        "elapsed_ms": dt_ms,
                    }
            except Exception:
                pass
        emit("Laya Fast-Path: quick chat (no screenshot)...")
        try:
            reply, llm_ms = _call_fast_chat(raw)
            if reply:
                dt_ms = round((time.perf_counter() - t_start) * 1000, 1)
                return {
                    "ok": True,
                    "fast_path": True,
                    "reply": reply,
                    "steps": [f"fast chat ({llm_ms:.0f} ms)"],
                    "decision": decision,
                    "mode": mode,
                    "elapsed_ms": dt_ms,
                }
        except Exception:
            pass

    return None


def call_vision_brain(
    messages: list[dict[str, Any]],
    *,
    mode: str = "cloud",
) -> tuple[dict[str, Any], float]:
    """Call Cloud gemini-3.1-flash-lite (0 VRAM), Local Qwen2.5-Omni-3B, or Ollama qwen3-vl:2b."""
    t0 = time.perf_counter()
    if mode == "omni":
        from ..engine import omni_local

        text_out, dt_ms = omni_local.chat(
            messages,
            max_tokens=320,
            temperature=0.1,
            auto_start=True,
        )
        return _extract_json(text_out), dt_ms

    if mode == "local":
        ollama_msgs: list[dict[str, Any]] = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, list):
                texts, images = [], []
                for part in content:
                    if part.get("type") == "text":
                        texts.append(str(part.get("text") or ""))
                    elif part.get("type") == "image_url":
                        raw_url = str((part.get("image_url") or {}).get("url") or "")
                        if "," in raw_url:
                            images.append(raw_url.split(",", 1)[1])
                entry: dict[str, Any] = {"role": m.get("role", "user"), "content": "\n".join(texts)}
                if images:
                    entry["images"] = images
                ollama_msgs.append(entry)
            else:
                ollama_msgs.append({"role": m.get("role", "user"), "content": str(content or "")})
        url = f"{OLLAMA_BASE}/api/chat"
        payload: dict[str, Any] = {
            "model": LOCAL_VL_MODEL,
            "messages": ollama_msgs,
            "stream": False,
            "think": False,
            "keep_alive": "25s",
            "options": {"temperature": 0.1, "num_predict": 320},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        text_out = str((data.get("message") or {}).get("content") or "").strip()
        return _extract_json(text_out), dt_ms

    url = f"{SPEECH_PROXY}/chat/completions"
    payload = {
        "model": CLOUD_MODEL,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": 320,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=35) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt_ms = (time.perf_counter() - t0) * 1000.0
    content = str(data["choices"][0]["message"].get("content") or "").strip()
    return _extract_json(content), dt_ms


def execute_action(act: dict[str, Any]) -> str:
    kind = str(act.get("action") or "").strip().lower()
    if kind == "open_url":
        url = str(act.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return f"Refused invalid URL: {url}"
        _open_url_in_vivaldi(url)
        time.sleep(1.0)
        return f"Opened in Vivaldi: {url}"

    if kind == "open_app":
        app = str(act.get("app") or "").strip().lower()
        cmds = {
            "infinipaint": ("Infinipaint", ["flatpak", "run", "com.infinipaint.infinipaint"]),
            "paint": ("Infinipaint", ["flatpak", "run", "com.infinipaint.infinipaint"]),
            "draw": ("Infinipaint", ["flatpak", "run", "com.infinipaint.infinipaint"]),
            "gimp": ("GIMP", ["flatpak", "run", "org.gimp.GIMP"]),
            "vivaldi": ("Vivaldi", ["flatpak", "run", "com.vivaldi.Vivaldi"]),
            "browser": ("Vivaldi", ["flatpak", "run", "com.vivaldi.Vivaldi"]),
            "files": ("Files", ["nautilus"]),
            "terminal": ("Terminal", ["ptyxis"]),
            "settings": ("Settings", ["gnome-control-center"]),
            "obsidian": ("Obsidian", ["flatpak", "run", "md.obsidian.Obsidian"]),
        }
        entry = cmds.get(app)
        if not entry:
            return f"Unknown app: {app}"
        label, cmd = entry
        _launch_cmd_detached(cmd)
        _wait_and_focus_window(label, timeout_s=2.0)
        return f"Launched {label}"

    if kind == "focus_window":
        title = str(act.get("title") or "").strip()
        r = subprocess.run([TINE_BIN, "focus", title], capture_output=True, text=True, timeout=4)
        return f"Focused '{title}'" if r.returncode == 0 else f"Focus failed: {r.stderr.strip()}"

    if kind == "click":
        x, y = int(act.get("x", 960)), int(act.get("y", 540))
        res = _send_tine_inputd({"action": "click", "x": x, "y": y, "button": "left", "double": bool(act.get("double", False))})
        return f"Clicked ({x},{y})" if res.get("ok") else f"Click failed: {res}"

    if kind == "drag":
        res = _send_tine_inputd({
            "action": "drag",
            "x1": int(act.get("x1", 600)),
            "y1": int(act.get("y1", 500)),
            "x2": int(act.get("x2", 900)),
            "y2": int(act.get("y2", 500)),
            "steps": int(act.get("steps", 24)),
            "duration_ms": 240,
        })
        return "Dragged" if res.get("ok") else f"Drag failed: {res}"

    if kind == "draw_shape":
        shape = str(act.get("shape") or "circle")
        pts = build_shape_points(shape, int(act.get("cx", 960)), int(act.get("cy", 540)), int(act.get("size", 180)))
        res = _send_tine_inputd({"action": "draw_path", "points": pts, "step_delay_ms": 5})
        return f"Drew {shape} ({len(pts)} pts)" if res.get("ok") else f"Draw failed: {res}"

    if kind == "draw_path":
        pts = act.get("points") or []
        if not isinstance(pts, list) or len(pts) < 2:
            return "Invalid draw_path points"
        clean = [[max(5, min(1915, int(p[0]))), max(40, min(1040, int(p[1])))] for p in pts[:120]]
        res = _send_tine_inputd({"action": "draw_path", "points": clean, "step_delay_ms": 5})
        return f"Drew path ({len(clean)} pts)" if res.get("ok") else f"Draw failed: {res}"

    if kind == "type":
        txt = str(act.get("text") or "")
        res = _send_tine_inputd({"action": "type", "text": txt})
        if act.get("press_enter"):
            _send_tine_inputd({"action": "key", "keys": "Return"})
        return f"Typed {len(txt)} chars" if res.get("ok") else f"Type failed: {res}"

    if kind == "key":
        combo = str(act.get("combo") or "Return")
        res = _send_tine_inputd({"action": "key", "keys": combo})
        return f"Pressed {combo}" if res.get("ok") else f"Key failed: {res}"

    if kind == "scroll":
        direction = str(act.get("direction") or "down").lower()
        k = "Page_Up" if direction == "up" else "Page_Down"
        _send_tine_inputd({"action": "key", "keys": k})
        return f"Scrolled {direction}"

    return f"Ignored unknown action: {kind}"


def transcribe_wav_bytes(wav_bytes: bytes) -> str:
    """Transcribe Arabic or English speech via port 8178 (Groq Whisper ~800ms, 0 MiB VRAM)."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        tf.write(wav_bytes)
        tmp = tf.name
    try:
        r = subprocess.run(
            ["curl", "-sf", "-F", f"file=@{tmp}", "-F", "model=whisper-large-v3-turbo", f"{SPEECH_PROXY}/audio/transcriptions"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if r.returncode == 0 and r.stdout:
            return str(json.loads(r.stdout).get("text") or "").strip()
        return ""
    finally:
        Path(tmp).unlink(missing_ok=True)


_TTS_LOCK = threading.Lock()
_TTS_PROC: subprocess.Popen | None = None


def stop_speaking() -> None:
    """Immediately interrupt active TTS playback (instant barge-in)."""
    global _TTS_PROC
    with _TTS_LOCK:
        proc = _TTS_PROC
        _TTS_PROC = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass


def speak_text(text: str) -> None:
    """Speak response via Google Gemini TTS (Enceladus, 24kHz PCM) using interruptible pw-play."""
    global _TTS_PROC
    clean = (text or "").strip()
    if not clean:
        return
    stop_speaking()
    try:
        req = urllib.request.Request(
            f"{SPEECH_PROXY}/audio/speech",
            data=json.dumps({"model": "gemini-tts", "voice": "Enceladus", "input": clean, "response_format": "wav"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            wav = resp.read()
        if not wav:
            return
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav)
            p = tf.name
        try:
            player = shutil.which("pw-play") or shutil.which("aplay")
            if player:
                proc = subprocess.Popen([player, p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with _TTS_LOCK:
                    _TTS_PROC = proc
                try:
                    proc.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                finally:
                    with _TTS_LOCK:
                        if _TTS_PROC is proc:
                            _TTS_PROC = None
        finally:
            Path(p).unlink(missing_ok=True)
    except Exception:
        pass


def run_omni_audio(
    wav_bytes: bytes,
    *,
    on_status: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Send recorded Arabic/English WAV directly to local Qwen2.5-Omni-3B (bypasses external STT)."""
    def emit(msg: str) -> None:
        if on_status:
            on_status(msg)

    t_start = time.perf_counter()
    if cancel_event and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "reply": "تم الإيقاف.", "steps": [], "decision": {"route": "audio"}, "mode": "omni", "elapsed_ms": 0.0}

    emit("Qwen2.5-Omni-3B: listening directly to audio...")
    try:
        from ..engine import omni_local

        reply, dt_ms = omni_local.ask_audio(wav_bytes, auto_start=True)
        total_ms = round((time.perf_counter() - t_start) * 1000, 1)
        return {
            "ok": bool(reply),
            "fast_path": True,
            "reply": reply or "لم أتمكن من فهم التسجيل، جرّب مجدداً.",
            "steps": [f"omni direct audio ({dt_ms:.0f} ms)"],
            "decision": {"route": "audio_omni", "risk_prob": 0.04, "latency_ms": round(dt_ms, 1)},
            "mode": "omni",
            "elapsed_ms": total_ms,
        }
    except Exception as exc:
        return {
            "ok": False,
            "reply": f"تعذّر تشغيل Qwen2.5-Omni-3B: {exc}",
            "steps": [],
            "decision": {"route": "audio_omni", "risk_prob": 0.0},
            "mode": "omni",
            "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
        }


def run_task(
    goal: str,
    *,
    mode: str = "cloud",
    max_steps: int = 5,
    on_status: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    allow_confirm: bool = False,
) -> dict[str, Any]:
    """Run Laya System-1 Fast-Path -> (fallback) Parallel Screen Vision -> Action loop."""
    def emit(msg: str) -> None:
        if on_status:
            on_status(msg)

    t_start = time.perf_counter()
    emit("Laya: checking route & safety...")
    decision = laya_check(goal)
    if decision.get("needs_confirm") and not allow_confirm:
        risk_pct = int(float(decision.get("risk_prob", 0)) * 100)
        return {
            "ok": False,
            "needs_confirm": True,
            "decision": decision,
            "reply": f"تنبيه أمان من Laya (خطورة {risk_pct}%): هل تؤكد تنفيذ هذا الطلب؟",
            "steps": [f"blocked by Laya safety gate ({decision.get('latency_ms', 0)} ms)"],
            "mode": mode,
            "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
        }

    # Instant System-1 Fast-Path (bypass VLM round-trip when deterministic!)
    fast = _try_laya_fast_path(goal, decision, emit, mode=mode, t_start=t_start)
    if fast is not None:
        return fast

    history: list[str] = []
    final_reply = ""
    img_edge = 1152 if mode == "cloud" else 896
    for step in range(1, max_steps + 1):
        if cancel_event and cancel_event.is_set():
            return {
                "ok": False,
                "cancelled": True,
                "reply": "تم الإيقاف.",
                "steps": history,
                "decision": decision,
                "mode": mode,
                "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
            }

        emit(f"Step {step}/{max_steps}: observing screen...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_wins = pool.submit(list_windows)
            f_apps = pool.submit(list_atspi_apps)
            f_img = pool.submit(capture_screen_jpeg_b64, img_edge, 72)
            wins = f_wins.result()
            apps = f_apps.result()
            img_b64 = f_img.result()

        ctx_text = (
            f"User goal: {goal}\n"
            f"Laya route: {decision.get('route')} (risk={decision.get('risk_prob')})\n"
            f"Open windows:\n{wins}\n"
            f"AT-SPI apps: {apps}\n"
            f"Completed steps: {history or ['none']}\n"
            f"Step {step} of {max_steps}. Choose next JSON action."
        )
        user_content: list[dict[str, Any]] = [{"type": "text", "text": ctx_text}]
        if img_b64:
            user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]

        brain_lbl = (
            "Qwen2.5-Omni-3B" if mode == "omni"
            else ("Qwen3-VL 2B" if mode == "local" else "Gemini 3.1 Flash Lite")
        )
        emit(f"Step {step}/{max_steps}: thinking ({brain_lbl})...")
        try:
            act, dt_ms = call_vision_brain(messages, mode=mode)
        except urllib.error.URLError as exc:
            return {
                "ok": False,
                "reply": f"تعذّر الاتصال بالنموذج ({mode}): {exc}",
                "steps": history,
                "decision": decision,
                "mode": mode,
                "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
            }
        except Exception as exc:
            return {
                "ok": False,
                "reply": f"خطأ تحليل الخطوة: {exc}",
                "steps": history,
                "decision": decision,
                "mode": mode,
                "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
            }

        kind = str(act.get("action") or "").strip().lower()
        if kind == "done":
            final_reply = str(act.get("reply") or "تم التنفيذ بنجاح.")
            history.append(f"done ({dt_ms:.0f} ms)")
            break

        say = str(act.get("say") or kind)
        emit(f"Step {step}: {say} ({dt_ms:.0f} ms)")
        outcome = execute_action(act)
        history.append(f"{kind}: {outcome} ({dt_ms:.0f} ms)")
        if not final_reply:
            final_reply = outcome
        time.sleep(0.3)

    try:
        subprocess.run([TINE_BIN, "hide-cursor"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except Exception:
        pass

    return {
        "ok": True,
        "fast_path": False,
        "reply": final_reply or "تم التنفيذ.",
        "steps": history,
        "decision": decision,
        "mode": mode,
        "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1),
    }
