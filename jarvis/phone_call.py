#!/usr/bin/env python3
"""Jarvis RK 800 — Free Mobile Chat & Calls Server + Cloudflare HTTPS Tunnel.

Single-session mobile companion & live calling server:
- Strictly pinned to the ONE single OpenCode session (`JARVIS RK 800`) — zero extra sessions.
- Two clean modes only: Chat (💬) and Calls (📞).
- Outgoing calls: realistic "تن تن Dialing…" ringback tone -> pickup chime -> instant
  pre-cached Enceladus greeting ("Hey, what's up?") -> full-duplex interruptible live talk.
- Incoming calls: real-time push over WebSocket + background polling endpoint `/api/incoming`
  so the `Jarvis RK 800` Android APK & Web App play a real Ringtone + vibration +
  full-screen Answer / Decline call UI whenever Jarvis calls!
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import html
import io
import json
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import uvicorn
from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import config as rkconfig
from . import logging as rklog
from . import paths
from .engine import conversation, desktop_engines, deterministic, memory, phone_caller, stt, tts
from .engine.brains import opencode as oc_brain
from .engine.router import Router
from .engine.tools import ToolExecutor

PORT = int(os.environ.get("JARVIS_PHONE_PORT") or phone_caller.PHONE_PORT)
CLOUDFLARED = shutil.which("cloudflared") or str(Path.home() / ".local/bin/cloudflared")
ICON_PATH = paths.PROJECT_DIR / "assets/icon/jarvis-rk-800-512.png"
_TUNNEL_URL_RE = re.compile(r"(https://[a-z0-9-]+\.trycloudflare\.com)")

PICKUP_GREETINGS = [
    ("ألو، أهلاً! معك جارفيس، شو الأخبار؟", "ar"),
    ("يا هلا! جارفيس معك، كيف أساعدك؟", "ar"),
    ("Hey, Jarvis here — what's up?", "en"),
    ("Hey, I'm right here — what do you need?", "en"),
]

SCHEDULED_CALLS_PATH = paths.STATE_DIR / "scheduled_calls.json"
INBOX_AUDIO_CARDS_PATH = paths.STATE_DIR / "inbox_audio_cards.json"
INBOX_AUDIO_DIR = paths.STATE_DIR / "inbox_audio_wav24k"
_AUDIO_TAG_RE = re.compile(r"\[audio:([a-z0-9_]+)\]")
_SCHEDULED_LOCK = threading.Lock()
_SCHEDULED_JOBS: dict[str, dict[str, Any]] = {}
_SCHEDULED_TASKS: dict[str, asyncio.Task] = {}


def _load_inbox_audio_cards() -> list[dict[str, Any]]:
    if not INBOX_AUDIO_CARDS_PATH.is_file():
        return []
    try:
        data = json.loads(INBOX_AUDIO_CARDS_PATH.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def _resolve_inbox_audio_wav(txt: str) -> bytes | None:
    m = _AUDIO_TAG_RE.search(txt or "")
    if not m:
        return None
    card_id = m.group(1)
    base_dir = INBOX_AUDIO_DIR.resolve()
    for card in _load_inbox_audio_cards():
        if card.get("id") != card_id:
            continue
        wav_raw = str(card.get("wav24k_path") or "").strip()
        if not wav_raw:
            return None
        p = Path(wav_raw).resolve()
        if base_dir not in p.parents or not p.is_file():
            return None
        return p.read_bytes()
    return None

_TOKEN = phone_caller.get_or_create_phone_token()
_TUNNEL_PROC: subprocess.Popen | None = None
_TUNNEL_STOP = threading.Event()
_CURRENT_PUBLIC_URL: str = ""

_CFG, _ = rkconfig.load()
_LOG = rklog.ActionLog(paths.ACTION_LOG)
_MEM = memory.Memory()
_CONV = conversation.ConversationStore(bool(_CFG.get("privacy", {}).get("save_conversations", True)))
_TOOLS = ToolExecutor(log=_LOG)
_ROUTER = Router(_CFG, _LOG, memory=_MEM, conversation=_CONV, tool_executor=_TOOLS)
_SPEAKER = tts.Speaker(_CFG)

# Connected live clients + active incoming call state
_WS_CLIENTS: set[WebSocket] = set()
_WS_LOCK = asyncio.Lock()
_INCOMING_CALL: dict[str, Any] = {"call_id": "", "reason": "", "ts": 0.0, "status": "idle"}
_INCOMING_LOCK = threading.Lock()
_INCOMING_GREETING_EVENT: asyncio.Event | None = None


def _check_token(tok: str | None) -> bool:
    return bool(tok) and secrets.compare_digest(str(tok), _TOKEN)


def _pcm24k_to_wav_bytes(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(pcm)
    return buf.getvalue()


_START_TIME = time.time()
_SYNTH_LOCK = threading.Lock()


def _detect_lan_ip() -> str:
    try:
        out = subprocess.check_output(["ip", "-4", "route", "get", "1.1.1.1"], text=True, timeout=2.0)
        toks = out.split()
        if "src" in toks:
            return toks[toks.index("src") + 1]
    except Exception:
        pass
    return "127.0.0.1"


def _detect_zerotier_ip() -> str:
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, timeout=2.0)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1].startswith("zt"):
                return parts[3].split("/", 1)[0]
    except Exception:
        pass
    return ""


def _user_name() -> str:
    try:
        cfg, _ = rkconfig.load()
        name = str((cfg.get("app") or {}).get("user_name") or "").strip()
        return name if name else "User"
    except Exception:
        return "User"


def _tts_provider_order(pref: str) -> list[str]:
    """Cloud-first TTS provider order.

    Default / Google AI Studio primary (`gemini`):
      Google AI Studio -> Fish Audio -> Retry Google -> Groq Orpheus -> Edge Neural -> Local (Voicebox -> Piper) LAST.
    """
    p = (pref or "gemini").strip().lower()
    if p == "fish":
        return ["fish", "gemini", "groq", "edge", "voicebox", "piper"]
    if p == "groq":
        return ["groq", "gemini", "fish", "gemini_retry", "edge", "voicebox", "piper"]
    if p == "edge":
        return ["edge", "gemini", "fish", "groq", "voicebox", "piper"]
    if p == "piper":
        return ["piper"]
    if p == "voicebox":
        return ["voicebox", "gemini", "fish", "edge", "piper"]
    # Default & "gemini": Google AI Studio PRIMARY -> Fish SECONDARY -> Retry Google if Fish runs out -> Groq -> Edge -> Local LAST
    return ["gemini", "fish", "gemini_retry", "groq", "edge", "voicebox", "piper"]


def _synth_sentence_wav_sync(text: str, lang: str) -> bytes:
    """Thread-safe 24 kHz WAV synthesis honoring cloud-first voice priority (Local strictly LAST)."""
    cfg, _ = rkconfig.load()
    cleaned = tts.clean_for_speech(text)
    if not cleaned:
        return b""
    eff_lang = tts.detect_speech_lang(cleaned, fallback=lang)
    with _SYNTH_LOCK:
        _SPEAKER.cfg = cfg
        sp = _SPEAKER
        cached = sp._phrase_cache_path(cleaned, eff_lang)
        if cached.is_file():
            try:
                raw = cached.read_bytes()
                if len(raw) > 200:
                    sp._last_provider = f"{cfg.get('voice', {}).get('tts_provider', 'gemini')}-cache"
                    return raw
            except OSError:
                pass
        pref = str(cfg.get("voice", {}).get("tts_provider") or "gemini").lower()
        order = _tts_provider_order(pref)

        for prov in order:
            if prov == "gemini" and sp._gemini_ready():
                pcm = sp._gemini_fetch_pcm(cleaned, eff_lang)
                if pcm and len(pcm) >= 400:
                    sp._last_provider = "gemini-studio"
                    sp._last_error = None
                    wav_b = _pcm24k_to_wav_bytes(pcm)
                    if len(cleaned) <= 140:
                        try:
                            cached.write_bytes(wav_b)
                        except OSError:
                            pass
                    return wav_b
            elif prov == "fish" and sp._fish_ready(eff_lang):
                pcm = sp._fish_fetch_pcm(cleaned, eff_lang)
                if pcm and len(pcm) >= 400:
                    sp._last_provider = "fish-audio"
                    sp._last_error = None
                    wav_b = _pcm24k_to_wav_bytes(pcm)
                    if len(cleaned) <= 140:
                        try:
                            cached.write_bytes(wav_b)
                        except OSError:
                            pass
                    return wav_b
            elif prov == "gemini_retry" and sp._gemini_has_key():
                pcm = sp._gemini_fetch_pcm(cleaned, eff_lang, force_retry=True)
                if pcm and len(pcm) >= 400:
                    sp._last_provider = "gemini-studio-retry"
                    sp._last_error = None
                    wav_b = _pcm24k_to_wav_bytes(pcm)
                    if len(cleaned) <= 140:
                        try:
                            cached.write_bytes(wav_b)
                        except OSError:
                            pass
                    return wav_b
            elif prov == "groq" and sp._groq_ready():
                wav_b = sp._groq_fetch_wav(cleaned, eff_lang)
                if wav_b and len(wav_b) >= 400:
                    sp._last_provider = "groq-orpheus"
                    sp._last_error = None
                    if len(cleaned) <= 140:
                        try:
                            cached.write_bytes(wav_b)
                        except OSError:
                            pass
                    return wav_b
            elif prov == "edge" and sp._edge_ready():
                tmp = sp._tmpdir / f"phone-edge-{int(time.time()*1000)}.wav"
                try:
                    if sp._edge_synthesize_wav(cleaned, eff_lang, tmp) and tmp.is_file():
                        sp._last_provider = "edge-neural"
                        return tmp.read_bytes()
                finally:
                    tmp.unlink(missing_ok=True)
            elif prov == "voicebox" and sp._voicebox_ready():
                pcm = sp._voicebox_fetch_pcm(cleaned, eff_lang)
                if pcm and len(pcm) >= 400:
                    sp._last_provider = "voicebox-local"
                    return _pcm24k_to_wav_bytes(pcm)
            elif prov == "piper":
                tmp = sp._tmpdir / f"phone-piper-{int(time.time()*1000)}.wav"
                try:
                    if sp.synthesize(cleaned, eff_lang, tmp) and tmp.is_file():
                        sp._last_provider = "piper-local"
                        return tmp.read_bytes()
                finally:
                    tmp.unlink(missing_ok=True)
    return b""


def _read_live_context() -> dict[str, Any]:
    """Gather real live local time, weather cache, and pending tasks (zero invented facts)."""
    now = datetime.now()
    hour = now.hour
    if 5 <= hour < 12:
        period_ar, period_en = "صباح الخير", "Good morning"
    elif 12 <= hour < 18:
        period_ar, period_en = "مساء الخير", "Good afternoon"
    else:
        period_ar, period_en = "مساء النور", "Good evening"

    h12 = hour % 12 or 12
    ampm_ar = "الصبح" if hour < 12 else ("الظهر" if hour < 16 else "المسا")
    time_ar = f"{h12}:{now.minute:02d} {ampm_ar}" if now.minute else f"{h12} تماماً {ampm_ar}"
    time_en = now.strftime("%I:%M %p").lstrip("0")

    weather_ar = ""
    weather_en = ""
    try:
        wpath = paths.DATA_DIR / "weather-cache.json"
        if wpath.is_file():
            w = json.loads(wpath.read_text(encoding="utf-8"))
            if time.time() - float(w.get("_ts") or 0.0) < 21600.0:
                temp = int(round(float(w.get("temp_c", 0))))
                desc = str(w.get("desc") or "").strip()
                weather_ar = f"الجو برا {temp} درجة" + (f" و{desc}" if desc else "")
                weather_en = f"it's {temp} degrees outside" + (f" and {desc}" if desc else "")
    except Exception:
        pass

    pending_tasks: list[str] = []
    try:
        hb = paths.DATA_DIR / "HEARTBEAT.md"
        if hb.is_file():
            for line in hb.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s.startswith(("- [ ]", "* [ ]")):
                    task = s[5:].strip()
                    if task:
                        pending_tasks.append(task[:80])
    except Exception:
        pass

    return {
        "period_ar": period_ar,
        "period_en": period_en,
        "time_ar": time_ar,
        "time_en": time_en,
        "weather_ar": weather_ar,
        "weather_en": weather_en,
        "pending_tasks": pending_tasks[:3],
    }


def _build_smart_jarvis_greeting(
    reason: str = "",
    lang: str = "ar",
    *,
    is_alarm: bool = False,
    at_label: str = "",
    incoming: bool = True,
) -> tuple[str, str]:
    """Generate a warm, natural, movie-level J.A.R.V.I.S. spoken opening (NEVER dead silence or stiff echo)."""
    ctx = _read_live_context()
    reason_clean = str(reason or "").strip()
    eff_lang = lang if lang in ("ar", "en") else tts.detect_speech_lang(reason_clean or "أهلاً", fallback="ar")
    generic_reasons = {
        "", "جارفس يتصل بك الآن", "جارفس يتصل بك الآن!", "جارفيس يتصل بك الآن",
        "جارفس يتصل بك الآن كما طلبت!", "جارفس يتصل بك الآن كما طلبت",
        "ألو، أنا جارفس!", "jarvis calling you now", "jarvis calling you back as requested!",
        "jarvis is calling you", "incoming call from jarvis",
    }
    is_generic = reason_clean.lower() in generic_reasons or "تطبيق جارفيس" in reason_clean

    tasks_ar = ""
    tasks_en = ""
    if ctx["pending_tasks"]:
        n = len(ctx["pending_tasks"])
        first_t = ctx["pending_tasks"][0]
        tasks_ar = f"، وعندك مهمة معلّقة: {first_t}" if n == 1 else f"، وعندك {n} مهام اليوم أولها {first_t}"
        tasks_en = f", and you have a task waiting: {first_t}" if n == 1 else f", and {n} pending tasks starting with {first_t}"

    if not incoming:
        if eff_lang == "ar":
            w_bit = f" و{ctx['weather_ar']}" if ctx["weather_ar"] else ""
            return (
                f"ألو، {ctx['period_ar']}! الساعة الآن {ctx['time_ar']}{w_bit}. أنا معك، شو حاب نعمل؟",
                "ar",
            )
        w_bit = f", and {ctx['weather_en']}" if ctx["weather_en"] else ""
        return (
            f"Hey, {ctx['period_en'].lower()}! It's {ctx['time_en']}{w_bit}. What can I help you with?",
            "en",
        )

    if is_alarm:
        if eff_lang == "ar":
            w_bit = f" {ctx['weather_ar']}." if ctx["weather_ar"] else ""
            return (
                f"{ctx['period_ar']}! الساعة صارت {ctx['time_ar']}، وهذا منبّهك اللي طلبته.{w_bit}{tasks_ar} صحصح وقولّي شو أول شي نبلّش فيه؟",
                "ar",
            )
        w_bit = f" Right now {ctx['weather_en']}." if ctx["weather_en"] else ""
        return (
            f"{ctx['period_en']}! It's {ctx['time_en']} — your wake-up call is here.{w_bit}{tasks_en} Ready to get moving?",
            "en",
        )

    if not is_generic:
        if eff_lang == "ar":
            w_bit = f" ({ctx['weather_ar']})" if ctx["weather_ar"] else ""
            return (
                f"ألو، {ctx['period_ar']}! اتصلت عليك عشان {reason_clean}. الساعة الآن {ctx['time_ar']}{w_bit}، شو حاب أعملك؟",
                "ar",
            )
        return (
            f"Hey, {ctx['period_en'].lower()}! I'm calling about {reason_clean}. It's {ctx['time_en']} — how do you want to handle it?",
            "en",
        )

    if eff_lang == "ar":
        w_bit = f" و{ctx['weather_ar']}" if ctx["weather_ar"] else ""
        return (
            f"ألو، {ctx['period_ar']}! معك جارفيس، الساعة الآن {ctx['time_ar']}{w_bit}{tasks_ar}. شو الأخبار وكيف أقدر أساعدك؟",
            "ar",
        )
    w_bit = f" and {ctx['weather_en']}" if ctx["weather_en"] else ""
    return (
        f"Hey, {ctx['period_en'].lower()}! Jarvis here — it's {ctx['time_en']}{w_bit}{tasks_en}. What's the move?",
        "en",
    )


def _save_scheduled_calls() -> None:
    try:
        SCHEDULED_CALLS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _SCHEDULED_LOCK:
            data = list(_SCHEDULED_JOBS.values())
        tmp = SCHEDULED_CALLS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SCHEDULED_CALLS_PATH)
    except Exception as exc:
        print(f"[jarvis-phone] save scheduled calls err: {exc}", file=sys.stderr, flush=True)


def _schedule_call_job(
    reason: str,
    delay_seconds: float,
    *,
    is_alarm: bool = False,
    at_label: str = "",
    job_id: str = "",
    fire_at: float = 0.0,
    persist: bool = True,
) -> dict[str, Any]:
    """Schedule a persistent wake-up alarm or callback that rings the Android app directly."""
    jid = job_id or secrets.token_hex(6)
    delay = max(1.0, min(86400.0, float(delay_seconds)))
    target_ts = float(fire_at) if fire_at > time.time() else (time.time() + delay)
    job = {
        "job_id": jid,
        "reason": str(reason or "جارفيس يتصل بك الآن").strip()[:240],
        "is_alarm": bool(is_alarm),
        "at_label": str(at_label or "").strip()[:60],
        "fire_at": target_ts,
        "delay_seconds": int(round(max(1.0, target_ts - time.time()))),
        "created_at": time.time(),
    }

    async def _runner() -> None:
        try:
            wait_s = max(0.0, target_ts - time.time())
            if wait_s > 0.0:
                await asyncio.sleep(wait_s)
            with _SCHEDULED_LOCK:
                active = _SCHEDULED_JOBS.pop(jid, None)
                _SCHEDULED_TASKS.pop(jid, None)
            _save_scheduled_calls()
            if active is not None:
                await _trigger_incoming_call(
                    active["reason"],
                    is_alarm=bool(active.get("is_alarm")),
                    at_label=str(active.get("at_label") or ""),
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[jarvis-phone] scheduled job {jid} err: {exc}", file=sys.stderr, flush=True)

    task = asyncio.create_task(_runner())
    with _SCHEDULED_LOCK:
        old = _SCHEDULED_TASKS.get(jid)
        if old and not old.done():
            old.cancel()
        _SCHEDULED_JOBS[jid] = job
        _SCHEDULED_TASKS[jid] = task
    if persist:
        _save_scheduled_calls()
    return job


def _load_and_arm_scheduled_calls() -> int:
    """Reload unexpired scheduled alarms/calls from disk on server restart."""
    if not SCHEDULED_CALLS_PATH.is_file():
        return 0
    try:
        items = json.loads(SCHEDULED_CALLS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(items, list):
        return 0
    now = time.time()
    armed = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        fire_at = float(item.get("fire_at") or 0.0)
        rem = fire_at - now
        if rem > 1.0:
            _schedule_call_job(
                str(item.get("reason") or "جارفيس يتصل بك الآن"),
                rem,
                is_alarm=bool(item.get("is_alarm")),
                at_label=str(item.get("at_label") or ""),
                job_id=str(item.get("job_id") or ""),
                fire_at=fire_at,
                persist=False,
            )
            armed += 1
    _save_scheduled_calls()
    return armed


def _prewarm_pickup_greetings() -> None:
    """Pre-cache both EN and AR pickup greetings so call pickup is instant."""
    for txt, lang in PICKUP_GREETINGS:
        try:
            _synth_sentence_wav_sync(txt, lang)
        except Exception:
            pass


def _load_single_session_history(limit: int = 30) -> list[dict[str, str]]:
    """Read recent messages directly from Jarvis's ONE pinned OpenCode session (or local store fallback)."""
    sid = oc_brain.load_shared_session_id() or oc_brain._find_existing_jarvis_session()
    svc = oc_brain._live_service()
    out: list[dict[str, str]] = []
    if sid and svc:
        base, headers = svc
        try:
            req = urllib.request.Request(f"{base}/api/session/{sid}/message?limit={int(limit)}", headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                raw = json.loads(resp.read().decode("utf-8", "replace"))
            items = raw.get("data", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for m in items:
                    if not isinstance(m, dict):
                        continue
                    info = m.get("info") if isinstance(m.get("info"), dict) else m
                    role = str(info.get("role") or m.get("type") or "").lower()
                    if role not in ("user", "assistant"):
                        continue
                    parts = m.get("parts") or m.get("content") or []
                    txts = [
                        str(p.get("text") or "").strip()
                        for p in parts
                        if isinstance(p, dict) and p.get("type") == "text" and str(p.get("text") or "").strip()
                    ]
                    joined = "\n".join(txts).strip()
                    if not joined:
                        continue
                    # Extract clean user text if wrapped by Jarvis router prompt prefix
                    if role == "user" and "Current message:" in joined:
                        joined = joined.split("Current message:", 1)[1].strip()
                    elif role == "user" and joined.startswith("[Telegram chat"):
                        segs = joined.split("\n\n", 1)
                        joined = segs[1].strip() if len(segs) > 1 else joined
                    if joined:
                        out.append({"role": "user" if role == "user" else "jarvis", "text": joined[:1400]})
        except Exception:
            out = []
    if not out:
        # Fallback to local conversation store if OpenCode service momentarily busy
        rows = _CONV.recent(limit)
        out = [{"role": ("user" if r == "user" else "jarvis"), "text": t} for r, t in rows if t.strip()]
    cards = [{"role": "jarvis", "text": str(c["text"])} for c in _load_inbox_audio_cards() if c.get("text")]
    if cards:
        out.extend(cards)
    return out[-limit:]


def _publish_discovery_gist(public_url: str) -> None:
    """Publish current live endpoint URLs (NO secrets!) to our unlisted GitHub Gist so the native Android app auto-connects forever."""
    gist_id_file = Path.home() / ".config" / "jarvis-rk-800" / "discovery_gist_id"
    if not gist_id_file.is_file():
        return
    gist_id = gist_id_file.read_text(encoding="utf-8").strip()
    if not gist_id:
        return
    gh_bin = "/home/linuxbrew/.linuxbrew/bin/gh"
    if not Path(gh_bin).is_file():
        import shutil
        gh_bin = shutil.which("gh") or ""
    if not gh_bin:
        return
    lan_ip = _detect_lan_ip()
    zt_ip = _detect_zerotier_ip()
    try:
        out = subprocess.check_output(["ip", "-4", "route", "get", "1.1.1.1"], text=True, timeout=2.0)
        toks = out.split()
        if "src" in toks:
            lan_ip = toks[toks.index("src") + 1]
    except Exception:
        pass
    payload = json.dumps({
        "public_url": public_url.rstrip("/"),
        "lan_url": f"http://{lan_ip}:{PORT}",
        "zerotier_url": f"http://{zt_ip}:{PORT}" if zt_ip else "",
        "updated_at": int(time.time()),
    }, indent=2)
    tmp_path = Path("/tmp/jarvis_endpoint_publish.json")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        # Upload under exact filename endpoint.json via GitHub REST API (gh api) — atomic & instant!
        api_body = json.dumps({"files": {"endpoint.json": {"content": payload}}})
        res = subprocess.run(
            [gh_bin, "api", "-X", "PATCH", f"/gists/{gist_id}", "--input", "-"],
            input=api_body,
            text=True,
            capture_output=True,
            timeout=15.0,
        )
        if res.returncode == 0:
            print(f"[jarvis-phone] Discovery Gist updated -> {public_url}", flush=True)
        else:
            print(f"[jarvis-phone] Discovery Gist err: {res.stderr[:160]}", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[jarvis-phone] Discovery Gist exc: {exc}", file=sys.stderr, flush=True)
    finally:
        tmp_path.unlink(missing_ok=True)


def _tunnel_supervisor() -> None:
    """Maintain a free Cloudflare Quick Tunnel (`https://*.trycloudflare.com`) for phone HTTPS mic access."""
    global _TUNNEL_PROC, _CURRENT_PUBLIC_URL
    if not Path(CLOUDFLARED).is_file():
        return
    while not _TUNNEL_STOP.is_set():
        try:
            proc = subprocess.Popen(
                [
                    CLOUDFLARED, "tunnel",
                    "--no-autoupdate",
                    "--protocol", "http2",
                    "--url", f"http://127.0.0.1:{PORT}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            _TUNNEL_PROC = proc
            assert proc.stdout is not None
            for line in proc.stdout:
                if _TUNNEL_STOP.is_set():
                    break
                m = _TUNNEL_URL_RE.search(line)
                if m:
                    url = m.group(1)
                    _CURRENT_PUBLIC_URL = url
                    phone_caller.PHONE_URL_PATH.parent.mkdir(parents=True, exist_ok=True)
                    phone_caller.PHONE_URL_PATH.write_text(url + "\n", encoding="utf-8")
                    print(f"[jarvis-phone] HTTPS tunnel live: {url}", flush=True)
                    threading.Thread(target=_publish_discovery_gist, args=(url,), daemon=True, name="gist-pub").start()
            proc.wait(timeout=3)
        except Exception as exc:
            print(f"[jarvis-phone] tunnel err: {exc}", file=sys.stderr, flush=True)
        finally:
            if _TUNNEL_PROC and _TUNNEL_PROC.poll() is None:
                try:
                    _TUNNEL_PROC.terminate()
                except OSError:
                    pass
            _TUNNEL_PROC = None
        if not _TUNNEL_STOP.is_set():
            _TUNNEL_STOP.wait(5.0)


def _tunnel_watchdog() -> None:
    """Every 60s verify the live Cloudflare HTTPS Quick Tunnel responds; auto-heal if stale."""
    fails = 0
    # Give fresh trycloudflare.com DNS 75s to propagate cleanly before first probe
    if _TUNNEL_STOP.wait(75.0):
        return
    while not _TUNNEL_STOP.wait(60.0):
        url = _CURRENT_PUBLIC_URL
        if not url or not url.startswith("https://"):
            continue
        ok = False
        try:
            req = urllib.request.Request(f"{url}/health", method="GET")
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                ok = resp.status == 200
        except Exception:
            # Fallback probe via Cloudflare 1.1.1.1 DoH + curl --resolve so local DNS
            # negative-caching never falsely kills a healthy tunnel.
            try:
                host = url.removeprefix("https://").split("/")[0]
                doh = urllib.request.Request(
                    f"https://1.1.1.1/dns-query?name={host}&type=A",
                    headers={"accept": "application/dns-json"},
                )
                with urllib.request.urlopen(doh, timeout=5.0) as r:
                    ans = json.loads(r.read().decode("utf-8", "replace")).get("Answer") or []
                ip = next((a["data"] for a in ans if a.get("type") == 1 and a.get("data")), "")
                if ip:
                    cp = subprocess.run(
                        ["curl", "-fsS", "--max-time", "8", "--resolve", f"{host}:443:{ip}", f"{url}/health"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                    )
                    ok = cp.returncode == 0
            except Exception:
                ok = False
        if ok:
            fails = 0
        else:
            fails += 1
            print(f"[jarvis-phone] tunnel watchdog miss {fails}/3 for {url}", file=sys.stderr, flush=True)
            if fails >= 3:
                fails = 0
                proc = _TUNNEL_PROC
                if proc and proc.poll() is None:
                    print("[jarvis-phone] tunnel watchdog restarting stale cloudflared...", file=sys.stderr, flush=True)
                    try:
                        proc.terminate()
                    except OSError:
                        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    armed = _load_and_arm_scheduled_calls()
    if armed:
        print(f"[jarvis-phone] restored {armed} persistent scheduled alarm(s)/call(s)", flush=True)
    if os.environ.get("JARVIS_PHONE_NO_TUNNEL") != "1":
        threading.Thread(target=_tunnel_supervisor, daemon=True, name="cf-tunnel").start()
        threading.Thread(target=_tunnel_watchdog, daemon=True, name="cf-watchdog").start()
    threading.Thread(target=_prewarm_pickup_greetings, daemon=True, name="phone-prewarm").start()
    try:
        yield
    finally:
        _TUNNEL_STOP.set()
        with _SCHEDULED_LOCK:
            for t in list(_SCHEDULED_TASKS.values()):
                if not t.done():
                    t.cancel()
        if _TUNNEL_PROC and _TUNNEL_PROC.poll() is None:
            try:
                _TUNNEL_PROC.terminate()
            except OSError:
                pass


app = FastAPI(title="Jarvis RK 800", lifespan=_lifespan)


async def _broadcast_ws(payload: dict[str, Any]) -> None:
    async with _WS_LOCK:
        dead: list[WebSocket] = []
        for ws in list(_WS_CLIENTS):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            _WS_CLIENTS.discard(ws)


async def _prewarm_incoming_greeting(cid: str, reason: str, is_alarm: bool, at_label: str, ready_ev: asyncio.Event) -> None:
    """Pre-synthesize the intelligent J.A.R.V.I.S. greeting WHILE the phone is ringing for instant 0ms pickup audio!"""
    try:
        lang = tts.detect_speech_lang(reason, fallback="ar")
        g_text, g_lang = _build_smart_jarvis_greeting(reason, lang, is_alarm=is_alarm, at_label=at_label, incoming=True)
        loop = asyncio.get_running_loop()
        wav_b = await loop.run_in_executor(None, _synth_sentence_wav_sync, g_text, g_lang)
        wav_b64 = base64.b64encode(wav_b).decode("ascii") if wav_b else ""
        with _INCOMING_LOCK:
            if _INCOMING_CALL.get("call_id") == cid:
                _INCOMING_CALL["greeting_text"] = g_text
                _INCOMING_CALL["greeting_lang"] = g_lang
                _INCOMING_CALL["greeting_wav_b64"] = wav_b64
                _INCOMING_CALL["greeting_provider"] = _SPEAKER._last_provider
    except Exception as exc:
        print(f"[jarvis-phone] prewarm incoming greeting err: {exc}", file=sys.stderr, flush=True)
    finally:
        ready_ev.set()


async def _trigger_incoming_call(reason: str, *, is_alarm: bool = False, at_label: str = "") -> dict[str, Any]:
    global _INCOMING_GREETING_EVENT
    cid = secrets.token_hex(8)
    now = time.time()
    clean_reason = str(reason or "جارفيس يتصل بك الآن").strip()[:240]
    rec = {
        "call_id": cid,
        "caller": "Jarvis RK800",
        "reason": clean_reason,
        "is_alarm": bool(is_alarm),
        "at_label": str(at_label or "").strip()[:60],
        "ts": now,
        "status": "ringing",
        "greeting_text": "",
        "greeting_lang": "",
        "greeting_wav_b64": "",
    }
    ev = asyncio.Event()
    _INCOMING_GREETING_EVENT = ev
    with _INCOMING_LOCK:
        _INCOMING_CALL.clear()
        _INCOMING_CALL.update(rec)
    # Pre-synthesize smart spoken greeting in background while phone rings!
    asyncio.create_task(_prewarm_incoming_greeting(cid, clean_reason, bool(is_alarm), str(at_label or ""), ev))
    public_rec = {k: v for k, v in rec.items() if not k.startswith("greeting_")}
    await _broadcast_ws({"type": "incoming_call", **public_rec})
    return public_rec


@app.get("/health")
@app.get("/api/ping")
def health() -> JSONResponse:
    cfg, _ = rkconfig.load()
    v = cfg.get("voice", {})
    b = cfg.get("brain", {})
    pref = str(v.get("tts_provider", "gemini"))
    with _SCHEDULED_LOCK:
        active_alarms = len(_SCHEDULED_JOBS)
    return JSONResponse({
        "ok": True,
        "app": "Jarvis RK 800",
        "version": "4.0.0",
        "port": PORT,
        "https_ready": bool(_CURRENT_PUBLIC_URL),
        "public_url": _CURRENT_PUBLIC_URL,
        "lan_url": f"http://{_detect_lan_ip()}:{PORT}",
        "zerotier_url": f"http://{_detect_zerotier_ip()}:{PORT}" if _detect_zerotier_ip() else "",
        "session_id": oc_brain.load_shared_session_id() or "",
        "tts_provider": pref,
        "tts_order": _tts_provider_order(pref),
        "last_tts_provider": _SPEAKER._last_provider,
        "gemini_voice": str(v.get("gemini_voice", "Enceladus")),
        "fish_voice_ar": str(v.get("fish_voice_ar", "b26519ebdcd14bec967c020c5aabc927")),
        "fish_voice_en": str(v.get("fish_voice_en", "14129c3e320149449d6bada6862f7338")),
        "voicebox_voice_ar": str(v.get("voicebox_voice_ar", "Gemini-Enceladus-AR")),
        "voicebox_voice_en": str(v.get("voicebox_voice_en", "Jarvis-George-EN")),
        "stt_provider": str(v.get("stt_provider", "groq")),
        "stt_model": str(v.get("stt_groq_model", "whisper-large-v3")),
        "brain_primary": str(b.get("primary", "mimo")),
        "active_alarms": active_alarms,
    })


@app.get("/api/settings")
def api_get_settings(token: str | None = Query(default=None)) -> JSONResponse:
    """Return real persisted Jarvis server voice/STT/brain settings & selectable voice catalogs."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    cfg, _ = rkconfig.load()
    v = cfg.get("voice", {})
    b = cfg.get("brain", {})
    return JSONResponse({
        "ok": True,
        "settings": {
            "tts_provider": str(v.get("tts_provider", "gemini")),
            "gemini_voice": str(v.get("gemini_voice", "Enceladus")),
            "voicebox_voice_ar": str(v.get("voicebox_voice_ar", "Gemini-Enceladus-AR")),
            "voicebox_voice_en": str(v.get("voicebox_voice_en", "Jarvis-George-EN")),
            "edge_voice_ar": str(v.get("edge_voice_ar", "ar-SA-HamedNeural")),
            "edge_voice_en": str(v.get("edge_voice_en", "en-GB-RyanNeural")),
            "stt_provider": str(v.get("stt_provider", "groq")),
            "stt_groq_model": str(v.get("stt_groq_model", "whisper-large-v3")),
            "arabic_tts_enabled": bool(v.get("arabic_tts_enabled", True)),
            "default_language": str(v.get("default_language", "ar")),
            "brain_primary": str(b.get("primary", "mimo")),
        },
        "options": {
            "tts_providers": ["gemini", "fish", "groq", "edge", "voicebox"],
            "gemini_voices": ["Enceladus", "Fenrir", "Charon", "Orus", "Puck", "Aoede", "Kore", "Zephyr"],
            "stt_providers": ["groq", "gemini", "local"],
            "edge_voices_ar": ["ar-SA-HamedNeural", "ar-JO-TaimNeural", "ar-AE-HamdanNeural", "ar-EG-ShakirNeural"],
            "edge_voices_en": ["en-GB-RyanNeural", "en-GB-ThomasNeural", "en-US-AndrewNeural"],
        },
    })


@app.patch("/api/settings")
async def api_patch_settings(request: Request, token: str | None = Query(default=None)) -> JSONResponse:
    """Validate and persist voice/STT changes directly to ~/.config/jarvis-rk-800/config.toml."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    cfg, _ = rkconfig.load()
    v = cfg.setdefault("voice", {})

    allowed_tts = {"gemini", "fish", "groq", "edge", "voicebox", "piper"}
    allowed_stt = {"groq", "gemini", "local", "auto"}
    allowed_gemini = {"Enceladus", "Fenrir", "Charon", "Orus", "Puck", "Aoede", "Kore", "Zephyr"}

    if "tts_provider" in body and str(body["tts_provider"]).lower() in allowed_tts:
        v["tts_provider"] = str(body["tts_provider"]).lower()
    if "gemini_voice" in body and str(body["gemini_voice"]) in allowed_gemini:
        v["gemini_voice"] = str(body["gemini_voice"])
    if "stt_provider" in body and str(body["stt_provider"]).lower() in allowed_stt:
        v["stt_provider"] = str(body["stt_provider"]).lower()
    if "edge_voice_ar" in body and str(body["edge_voice_ar"]).startswith("ar-"):
        v["edge_voice_ar"] = str(body["edge_voice_ar"])
    if "edge_voice_en" in body and str(body["edge_voice_en"]).startswith("en-"):
        v["edge_voice_en"] = str(body["edge_voice_en"])
    if "arabic_tts_enabled" in body:
        v["arabic_tts_enabled"] = bool(body["arabic_tts_enabled"])
    if "default_language" in body and str(body["default_language"]) in ("ar", "en"):
        v["default_language"] = str(body["default_language"])

    rkconfig.save(cfg)
    with _SYNTH_LOCK:
        _SPEAKER.cfg = cfg
    return api_get_settings(token=token)


@app.get("/api/diagnostics")
def api_diagnostics(token: str | None = Query(default=None)) -> JSONResponse:
    """Return real live server diagnostics: router, TTS/STT providers, tunnel, Gist, session, uptime."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    cfg, _ = rkconfig.load()
    stt_ok, stt_msg = stt.available(str(cfg.get("voice", {}).get("stt_model", "small")))
    gist_file = Path.home() / ".config" / "jarvis-rk-800" / "discovery_gist_id"
    gist_id = gist_file.read_text(encoding="utf-8").strip() if gist_file.is_file() else ""
    with _SYNTH_LOCK:
        _SPEAKER.cfg = cfg
        tts_stat = _SPEAKER.status()
        vb_up = _SPEAKER._voicebox_ready()
    return JSONResponse({
        "ok": True,
        "uptime_seconds": int(time.time() - _START_TIME),
        "session_id": oc_brain.load_shared_session_id() or "",
        "public_url": _CURRENT_PUBLIC_URL,
        "lan_url": f"http://{_detect_lan_ip()}:{PORT}",
        "gist_configured": bool(gist_id),
        "router": _ROUTER.status(),
        "tts": {
            "provider": tts_stat.get("provider"),
            "gemini_voice": tts_stat.get("gemini_voice"),
            "gemini_configured": tts_stat.get("gemini_configured"),
            "voicebox_ready": vb_up,
            "edge_voice_ar": tts_stat.get("edge_voice_ar"),
            "edge_voice_en": tts_stat.get("edge_voice_en"),
            "last_error": tts_stat.get("error"),
        },
        "stt": {
            "ready": stt_ok,
            "detail": stt_msg,
            "provider": str(cfg.get("voice", {}).get("stt_provider", "groq")),
            "model": str(cfg.get("voice", {}).get("stt_groq_model", "whisper-large-v3")),
        },
    })


def _collect_system_metrics() -> dict[str, Any]:
    cpu_load = 0.0
    cpu_percent = 0
    ram_used_gb = 0.0
    ram_total_gb = 0.0
    ram_percent = 0
    sys_uptime = 0
    try:
        load_txt = Path("/proc/loadavg").read_text(encoding="utf-8").strip().split()
        cpu_load = float(load_txt[0])
        cores = max(1, os.cpu_count() or 1)
        cpu_percent = min(100, max(0, int(round((cpu_load / cores) * 100))))
    except Exception:
        pass
    try:
        meminfo = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                val = parts[1].strip().split()[0]
                meminfo[parts[0].strip()] = int(val)
        total_kb = meminfo.get("MemTotal", 0)
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        if total_kb > 0:
            used_kb = max(0, total_kb - avail_kb)
            ram_total_gb = round(total_kb / (1024 * 1024), 1)
            ram_used_gb = round(used_kb / (1024 * 1024), 1)
            ram_percent = min(100, max(0, int(round((used_kb / total_kb) * 100))))
    except Exception:
        pass
    try:
        up_txt = Path("/proc/uptime").read_text(encoding="utf-8").strip().split()
        sys_uptime = int(float(up_txt[0]))
    except Exception:
        pass
    return {
        "cpu_load_1m": round(cpu_load, 2),
        "cpu_percent": cpu_percent,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
        "ram_percent": ram_percent,
        "uptime_seconds": sys_uptime,
        "phone_uptime_seconds": int(time.time() - _START_TIME),
    }


def _collect_services_status() -> list[dict[str, Any]]:
    tracked = [
        ("jarvis-rk-800.service", "Jarvis Core", "core"),
        ("jarvis-phone.service", "Mobile Server", "network"),
        ("jarvis-vcursor.service", "Visual Cursor", "desktop"),
        ("opencode-web.service", "OpenCode AI", "brain"),
        ("opencode-telegram.service", "Telegram Bridge", "chat"),
        ("hyper-agent-office.service", "Hyper Agent Office", "studio"),
    ]
    unit_names = [u for u, _, _ in tracked]
    states: list[str] = ["unknown"] * len(tracked)
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", *unit_names],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        for i in range(min(len(lines), len(states))):
            states[i] = lines[i]
    except Exception:
        pass

    items: list[dict[str, Any]] = []
    for (unit, label, category), st in zip(tracked, states):
        items.append({
            "id": unit.replace(".service", ""),
            "label": label,
            "category": category,
            "status": st,
            "active": st == "active",
        })

    # Add Cloudflared & ZeroTier network status items
    items.append({
        "id": "cloudflared",
        "label": "Cloudflare Tunnel",
        "category": "network",
        "status": "active" if bool(_CURRENT_PUBLIC_URL) else "inactive",
        "active": bool(_CURRENT_PUBLIC_URL),
    })
    zt_active = any(Path("/sys/class/net").glob("zt*"))
    items.append({
        "id": "zerotier",
        "label": "ZeroTier Mesh",
        "category": "network",
        "status": "active" if zt_active else "inactive",
        "active": zt_active,
    })
    return items


def _collect_opencode_sessions(pinned_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        svc = oc_brain._live_service()
        if not svc:
            return out
        base, headers = svc
        req = urllib.request.Request(f"{base}/api/session", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=1.6) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        data = raw.get("data", raw) if isinstance(raw, dict) else raw
        if isinstance(data, list):
            # Sort newest updated first
            def _ts(item: dict[str, Any]) -> float:
                tm = item.get("time") or {}
                if isinstance(tm, dict):
                    return float(tm.get("updated") or tm.get("created") or 0)
                return 0.0

            data.sort(key=_ts, reverse=True)
            for item in data[:8]:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "")
                title = str(item.get("title") or sid or "Session").strip()
                ts_ms = _ts(item)
                updated_sec = int(ts_ms / 1000) if ts_ms > 1e11 else int(ts_ms)
                age_sec = max(0, int(time.time()) - updated_sec) if updated_sec > 0 else 999999
                out.append({
                    "id": sid,
                    "title": title[:72],
                    "updated_at": updated_sec,
                    "is_pinned": bool(pinned_id and sid == pinned_id),
                    "active": age_sec < 300,
                })
    except Exception:
        pass
    return out


@app.get("/api/tasks")
def api_tasks(token: str | None = Query(default=None)) -> JSONResponse:
    """Return live running Jarvis tasks, desktop engines, OpenCode sessions, alarms & system telemetry."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    cfg, _ = rkconfig.load()
    pinned = oc_brain.load_shared_session_id() or ""
    services = _collect_services_status()
    core_active = any(s["id"] == "jarvis-rk-800" and s["active"] for s in services)

    try:
        eng_stat = desktop_engines.get_engines_status(cfg)
    except Exception:
        eng_stat = {
            "active": str(cfg.get("app", {}).get("desktop_engine", "tine")),
            "tine": {"ready": False},
            "deskdive": {"ready": False},
        }

    now = time.time()
    with _SCHEDULED_LOCK:
        alarms = [
            {
                "id": str(j.get("id") or ""),
                "reason": str(j.get("reason") or "Scheduled Call"),
                "at_label": str(j.get("at_label") or ""),
                "fire_at": float(j.get("fire_at") or 0),
                "remaining_seconds": max(0, int(round(float(j.get("fire_at", 0)) - now))),
                "is_alarm": bool(j.get("is_alarm", False)),
            }
            for j in _SCHEDULED_JOBS.values()
        ]
    alarms.sort(key=lambda x: float(x.get("fire_at") or 0.0))

    sessions = _collect_opencode_sessions(pinned)
    system = _collect_system_metrics()
    active_count = (
        sum(1 for s in services if s["active"])
        + len(alarms)
        + sum(1 for sess in sessions if sess["active"])
    )

    return JSONResponse({
        "ok": True,
        "timestamp": int(now),
        "active_count": active_count,
        "engine": {
            "core_active": core_active,
            "state": "active" if core_active else "offline",
            "desktop_engine": str(eng_stat.get("active") or "tine"),
            "tine_ready": bool((eng_stat.get("tine") or {}).get("ready", False)),
            "deskdive_ready": bool((eng_stat.get("deskdive") or {}).get("ready", False)),
            "brain_primary": str(cfg.get("brain", {}).get("primary", "mimo")),
            "tts_provider": str(cfg.get("voice", {}).get("tts_provider", "gemini")),
            "session_id": pinned,
        },
        "opencode_sessions": sessions,
        "scheduled_calls": alarms,
        "services": services,
        "system": system,
    })


@app.post("/api/tasks/engine")
async def api_tasks_set_engine(request: Request, token: str | None = Query(default=None)) -> JSONResponse:
    """Switch active desktop control engine ('tine' | 'deskdive') live from the phone app."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    engine = str((body or {}).get("engine") or "").strip().lower()
    if engine not in desktop_engines.VALID_ENGINES:
        return JSONResponse({"error": "invalid_engine", "allowed": list(desktop_engines.VALID_ENGINES)}, status_code=400)
    try:
        res = desktop_engines.set_active_engine(engine)
        return JSONResponse({"ok": True, "engine": engine, "result": res})
    except Exception as exc:
        return JSONResponse({"error": "switch_failed", "detail": str(exc)}, status_code=500)


@app.get("/icon.png")
def app_icon():
    if ICON_PATH.is_file():
        return FileResponse(str(ICON_PATH), media_type="image/png")
    return JSONResponse({"error": "icon missing"}, status_code=404)


@app.get("/manifest.json")
def pwa_manifest(token: str | None = Query(default=None)):
    start = f"/?token={token}" if _check_token(token) else "/"
    return JSONResponse({
        "name": "Jarvis RK 800",
        "short_name": "Jarvis RK800",
        "description": "Jarvis RK800 Chat & Live Calls — Single OpenCode Session",
        "start_url": start,
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#04070E",
        "theme_color": "#04070E",
        "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
    })


@app.get("/api/endpoint")
def api_endpoint(token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({
        "ok": True,
        "public_url": _CURRENT_PUBLIC_URL,
        "lan_url": f"http://{_detect_lan_ip()}:{PORT}",
        "session_id": oc_brain.load_shared_session_id() or "",
    })


@app.get("/api/history")
def api_history(token: str | None = Query(default=None), limit: int = Query(default=28)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({
        "ok": True,
        "session_id": oc_brain.load_shared_session_id() or "",
        "messages": _load_single_session_history(limit=max(5, min(60, limit))),
    })


@app.get("/api/incoming")
def api_incoming(token: str | None = Query(default=None), since: float = Query(default=0.0)):
    """Lightweight poll endpoint used by the Android APK background JarvisCallService."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with _INCOMING_LOCK:
        cur = {k: v for k, v in _INCOMING_CALL.items() if not k.startswith("greeting_")}
    fresh = (
        cur.get("status") == "ringing"
        and cur.get("call_id")
        and float(cur.get("ts") or 0.0) > float(since)
        and (time.time() - float(cur.get("ts") or 0.0)) < 45.0
    )
    return JSONResponse({"ringing": bool(fresh), "call": cur if fresh else None, "server_ts": time.time()})


@app.get("/api/scheduled-calls")
def api_scheduled_calls(token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    now = time.time()
    with _SCHEDULED_LOCK:
        items = [
            {**j, "remaining_seconds": max(0, int(round(float(j.get("fire_at", 0)) - now)))}
            for j in _SCHEDULED_JOBS.values()
        ]
    items.sort(key=lambda x: float(x.get("fire_at") or 0.0))
    return JSONResponse({"ok": True, "scheduled_calls": items})


@app.delete("/api/scheduled-calls/{job_id}")
def api_delete_scheduled_call(job_id: str, token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with _SCHEDULED_LOCK:
        job = _SCHEDULED_JOBS.pop(job_id, None)
        task = _SCHEDULED_TASKS.pop(job_id, None)
    if task and not task.done():
        task.cancel()
    _save_scheduled_calls()
    return JSONResponse({"ok": True, "deleted": bool(job), "job_id": job_id})


@app.post("/api/ring")
async def api_ring(request: Request, token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason") or "جارفيس يتصل بك الآن!")
    delay_s = float((body or {}).get("delay_seconds") or 0.0)
    is_alarm = bool((body or {}).get("is_alarm", False))
    at_label = str((body or {}).get("at_label") or "").strip()
    if delay_s > 0.5:
        job = _schedule_call_job(reason, delay_s, is_alarm=is_alarm, at_label=at_label)
        return JSONResponse({"ok": True, "scheduled": True, **job})
    rec = await _trigger_incoming_call(reason, is_alarm=is_alarm, at_label=at_label)
    return JSONResponse({"ok": True, "call": rec})


@app.post("/api/internal/ring")
async def api_internal_ring(request: Request):
    """Localhost-only trigger called by `phone_caller.call_user()` when Jarvis calls the user."""
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    reason = str((body or {}).get("reason") or "جارفيس يتصل بك الآن!")
    delay_s = float((body or {}).get("delay_seconds") or 0.0)
    is_alarm = bool((body or {}).get("is_alarm", False))
    at_label = str((body or {}).get("at_label") or "").strip()
    if delay_s > 0.5:
        job = _schedule_call_job(reason, delay_s, is_alarm=is_alarm, at_label=at_label)
        return JSONResponse({"ok": True, "scheduled": True, **job})
    rec = await _trigger_incoming_call(reason, is_alarm=is_alarm, at_label=at_label)
    return JSONResponse({"ok": True, "call": rec})


@app.post("/api/call_ack")
async def api_call_ack(request: Request, token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = str((body or {}).get("call_id") or "")
    action = str((body or {}).get("action") or "answered")
    with _INCOMING_LOCK:
        if not cid or _INCOMING_CALL.get("call_id") == cid:
            _INCOMING_CALL["status"] = action
    await _broadcast_ws({"type": "call_ended_ring", "call_id": cid, "action": action})
    return JSONResponse({"ok": True})


@app.post("/api/speak")
async def api_speak(request: Request, token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    txt = str((body or {}).get("text") or "").strip()[:500]
    if not txt:
        return JSONResponse({"error": "empty text"}, status_code=400)
    pre_wav = _resolve_inbox_audio_wav(txt)
    if pre_wav:
        return JSONResponse({"ok": True, "wav_b64": base64.b64encode(pre_wav).decode("ascii")})
    lang = tts.detect_speech_lang(txt, "ar")
    wav_b = await asyncio.get_running_loop().run_in_executor(None, _synth_sentence_wav_sync, txt, lang)
    if not wav_b:
        return JSONResponse({"error": "tts failed"}, status_code=500)
    return JSONResponse({"ok": True, "wav_b64": base64.b64encode(wav_b).decode("ascii")})


@app.get("/api/apex-audio/{card_id}")
async def api_apex_audio(card_id: str, token: str | None = Query(default=None)):
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    for card in _load_inbox_audio_cards():
        if card.get("id") == card_id:
            mp3_raw = str(card.get("mp3_path") or "").strip()
            p = Path(mp3_raw) if mp3_raw else None
            if p and p.is_file():
                return FileResponse(str(p), media_type="audio/mpeg", filename=p.name)
    return JSONResponse({"error": "not found"}, status_code=404)


@app.get("/apex-voices")
async def apex_voices_page(token: str | None = Query(default=None)):
    if not _check_token(token):
        return HTMLResponse("<h3>Unauthorized</h3>", status_code=401)
    tok_q = urllib.parse.quote(str(token or ""))
    cards_html = []
    for c in _load_inbox_audio_cards():
        cid = html.escape(str(c.get("id") or ""))
        idx = int(c.get("index") or 0)
        name = html.escape(str(c.get("legend_name") or ""))
        ver = html.escape(str(c.get("version") or ""))
        dur = html.escape(str(c.get("duration_s") or ""))
        src = f"/api/apex-audio/{cid}?token={tok_q}"
        cards_html.append(
            f"<div class='card'><div class='t'>{idx}. {name} <span>{ver} · {dur}s</span></div>"
            f"<audio controls preload='none' src='{src}'></audio></div>"
        )
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Jarvis Inbox — Apex Voices</title>"
        "<style>body{background:#0b101b;color:#eef2ff;font-family:system-ui,sans-serif;padding:16px;max-width:720px;margin:auto}"
        ".card{background:#141b2d;border:1px solid #26324d;border-radius:12px;padding:12px 14px;margin:10px 0}"
        ".t{font-weight:600;margin-bottom:8px}.t span{color:#93c5fd;font-weight:400;font-size:.9em}"
        "audio{width:100%}</style></head><body>"
        "<h2>Apex Legends Voice Auditions (17)</h2>"
        + "".join(cards_html)
        + "</body></html>"
    )
    return HTMLResponse(doc)


async def _execute_fast_intent(txt: str, lang: str) -> tuple[str, str] | None:
    """Execute deterministic call/alarm/system intents instantaneously (<50ms) with ZERO Telegram links."""
    intent = deterministic.parse(txt)
    if not intent:
        return None
    eff_lang = intent.lang or lang

    if intent.name == "call_phone":
        delay_s = float(intent.slots.get("delay_seconds") or 0.0)
        is_alarm = bool(intent.slots.get("is_alarm", False))
        at_label = str(intent.slots.get("at_label") or "").strip()
        call_reason = str(intent.slots.get("reason") or (
            f"منبّه الاستيقاظ — الساعة {at_label}" if (is_alarm and at_label)
            else "جارفيس يتصل بك الآن كما طلبت" if eff_lang == "ar"
            else "Jarvis calling you back as requested"
        ))
        if delay_s > 0.5:
            _schedule_call_job(call_reason, delay_s, is_alarm=is_alarm, at_label=at_label)
            label = phone_caller.format_delay(delay_s, is_ar=(eff_lang == "ar"))
            if is_alarm and at_label:
                spoken = (
                    f"تم، ضبطتلك منبّه الاتصال على الساعة {at_label}، يعني بعد {label}. راح أرن على تطبيق جارفيس مباشرة وأصحّيك!"
                    if eff_lang == "ar"
                    else f"Done, your wake-up call is set for {at_label} in {label}. I'll ring the Jarvis app directly."
                )
            else:
                spoken = (
                    f"تمام، راح أرن على تطبيق جارفيس بعد {label} بالضبط."
                    if eff_lang == "ar"
                    else f"Got it, I'll ring your Jarvis app in {label}."
                )
        else:
            await _trigger_incoming_call(call_reason, is_alarm=is_alarm, at_label=at_label)
            spoken = (
                "أبشر، عم أرن على تطبيق جارفيس هلأ!"
                if eff_lang == "ar"
                else "Ringing your Jarvis app right now!"
            )
        return spoken, eff_lang

    if intent.name == "time":
        ctx = _read_live_context()
        spoken = (
            f"الساعة الآن {ctx['time_ar']}."
            if eff_lang == "ar"
            else f"It's {ctx['time_en']} right now."
        )
        return spoken, eff_lang

    if intent.name == "date":
        now = datetime.now()
        spoken = (
            f"اليوم {now.strftime('%A')}، {now.day} {now.strftime('%B')} {now.year}."
            if eff_lang == "ar"
            else f"Today is {now.strftime('%A, %B')} {now.day}, {now.year}."
        )
        return spoken, eff_lang

    if intent.name == "sysinfo":
        try:
            from .engine.actions import system as sys_act
            ok_sys, summary_txt, data = sys_act.sysinfo()
            if ok_sys:
                if eff_lang == "ar" and isinstance(data, dict):
                    cpu = int(round(float(data.get("cpu_percent", 0))))
                    mem = data.get("mem") or {}
                    used_gb = float(mem.get("used_gb", 0.0))
                    total_gb = float(mem.get("total_gb", 0.0))
                    ram = int(round(100.0 * used_gb / total_gb)) if total_gb > 0 else 0
                    gpu = data.get("gpu") or {}
                    gpu_t = gpu.get("temp_c")
                    g_bit = f" وحرارة الكرت {int(round(float(gpu_t)))} درجة" if gpu_t is not None else ""
                    return f"النظام شغّال تمام ، المعالج {cpu} بالمية والرام {ram} بالمية{g_bit}.", eff_lang
                return str(summary_txt)[:240], eff_lang
        except Exception:
            pass

    if intent.name in ("volume_mute", "volume_set", "volume_step"):
        try:
            from .engine.actions import system as sys_act
            if intent.name == "volume_mute":
                m = bool(intent.slots.get("mute", True))
                sys_act.volume_mute(m)
                spoken = ("كتمت صوت الكمبيوتر." if m else "رجّعت صوت الكمبيوتر.") if eff_lang == "ar" else ("Desktop audio muted." if m else "Desktop audio unmuted.")
                return spoken, eff_lang
            if intent.name == "volume_set":
                lvl = int(intent.slots.get("level", 50))
                sys_act.volume_set(lvl)
                spoken = f"ضبطت صوت الجهاز على {lvl} بالمية." if eff_lang == "ar" else f"Desktop volume set to {lvl} percent."
                return spoken, eff_lang
            delta = int(intent.slots.get("delta", 10))
            sys_act.volume_step(delta)
            spoken = ("رفعت الصوت." if delta > 0 else "وطّيت الصوت.") if eff_lang == "ar" else ("Volume raised." if delta > 0 else "Volume lowered.")
            return spoken, eff_lang
        except Exception:
            pass

    if intent.name in ("media_toggle", "media_next", "media_prev"):
        try:
            from .engine.actions import system as sys_act
            if intent.name == "media_toggle":
                sys_act.media_toggle()
                return ("تم تبديل تشغيل الوسائط." if eff_lang == "ar" else "Toggled media playback."), eff_lang
            if intent.name == "media_next":
                sys_act.media_next()
                return ("انتقلت للمقطع التالي." if eff_lang == "ar" else "Skipped to the next track."), eff_lang
            sys_act.media_prev()
            return ("رجعت للمقطع السابق." if eff_lang == "ar" else "Went back to the previous track."), eff_lang
        except Exception:
            pass

    return None


_TOOL_ACTION_HINT_RE = re.compile(
    r"(\b(open|launch|click|browse|search the web|google|youtube|screenshot|obsidian|note|file|run command|terminal|generate image)\b"
    r"|افتح|شغل تطبيق|ابحث على النت|متصفح|فيفالدي|شاشة|سكرين|ملاحظة|اوبسيديان|ملف|صورة|ولّد صورة)",
    re.IGNORECASE,
)


def _call_system_instruction(lang: str) -> str:
    ctx = _read_live_context()
    with _SCHEDULED_LOCK:
        alarm_count = len(_SCHEDULED_JOBS)
    t_info = ctx["time_ar"] if lang == "ar" else ctx["time_en"]
    w_info = ctx["weather_ar"] if lang == "ar" else ctx["weather_en"]
    tasks_info = "; ".join(ctx["pending_tasks"]) if ctx["pending_tasks"] else "none"
    lang_rule = (
        "Reply ONLY in smooth, warm, natural conversational Jordanian/Levantine-friendly Arabic (like a sharp real human co-pilot on a phone call). Never mix Chinese, Japanese, French, or awkward robotic MSA clichés like 'يسعدني مساعدتك' or 'يا سيدي'."
        if lang == "ar"
        else "Reply ONLY in crisp, articulate, warm, lightly witty spoken English like Iron Man's J.A.R.V.I.S. (never call the user 'sir' and never reply in Arabic)."
    )
    return (
        "You are JARVIS RK 800, your intelligent personal AI assistant on a LIVE voice phone call.\n"
        f"Live context right now: Local time is {t_info}. Weather: {w_info or 'unavailable'}. "
        f"Active wake-up alarms: {alarm_count}. Pending tasks: {tasks_info}.\n"
        "Your real system architecture (never invent inaccurate facts): the companion Android app 'Jarvis RK 800' "
        "automatically switches between Home Wi-Fi LAN, ZeroTier mesh, and an auto-healing Cloudflare HTTPS Tunnel "
        "(discovered via GitHub Gist), so when Wi-Fi disconnects and he moves to 4G/5G, the app reconnects automatically "
        "over Cloudflare HTTPS / ZeroTier and keeps receiving direct incoming rings and live voice calls with zero Telegram links.\n"
        f"{lang_rule}\n"
        "Strict live-call rules:\n"
        "- Answer directly first with genuine intelligence, accuracy, and warmth.\n"
        "- Keep replies to 1 to 3 crisp spoken sentences (under 55 words total).\n"
        "- ZERO markdown, ZERO asterisks, ZERO bullet lists, ZERO emojis, ZERO URLs, ZERO code."
    )


def _ask_fast_live_call_brain(user_text: str, lang: str) -> tuple[str, str]:
    """Ultra-fast (<1.5s), movie-level J.A.R.V.I.S. voice brain using Gemini 3 Flash -> Groq fallback."""
    sys_inst = _call_system_instruction(lang)
    recent = _CONV.recent(6)
    gkey = _SPEAKER._free_llm_key("google-ai-studio", ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    if gkey:
        contents: list[dict[str, Any]] = []
        for role, val in recent[-6:]:
            v = val.strip()
            if not v or "[LIVE PHONE CALL" in v:
                continue
            contents.append({
                "role": "user" if role == "user" else "model",
                "parts": [{"text": v[:300]}],
            })
        contents.append({"role": "user", "parts": [{"text": user_text}]})
        payload = json.dumps({
            "systemInstruction": {"parts": [{"text": sys_inst}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.45, "maxOutputTokens": 220},
        }).encode("utf-8")
        for model in ("gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-flash-lite-latest"):
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gkey}"
                req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                cands = data.get("candidates") or []
                if not cands:
                    continue
                parts = (cands[0].get("content") or {}).get("parts") or []
                txt = " ".join(str(p.get("text") or "").strip() for p in parts if isinstance(p, dict)).strip()
                if txt:
                    return txt, f"gemini:{model}"
            except Exception:
                continue

    qkey = _SPEAKER._free_llm_key("groq-cloud", ("GROQ_API_KEY",))
    if qkey:
        msgs: list[dict[str, str]] = [{"role": "system", "content": sys_inst}]
        for role, val in recent[-4:]:
            v = val.strip()
            if v and "[LIVE PHONE CALL" not in v:
                msgs.append({"role": "user" if role == "user" else "assistant", "content": v[:260]})
        msgs.append({"role": "user", "content": user_text})
        for model in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b"):
            try:
                req = urllib.request.Request(
                    "https://api.groq.com/openai/v1/chat/completions",
                    data=json.dumps({"model": model, "messages": msgs, "max_tokens": 220, "temperature": 0.45}).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {qkey}",
                        "Content-Type": "application/json",
                        "User-Agent": "JarvisRK800/3.5",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                txt = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if txt:
                    # Strip any <think>...</think> reasoning block if emitted
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.DOTALL).strip()
                    if txt:
                        return txt, f"groq:{model}"
            except Exception:
                continue
    return "", ""


def _build_live_call_prompt(user_text: str, lang: str) -> str:
    """Frame a live phone call turn for OpenCode tool-capable fallback."""
    return f"{_call_system_instruction(lang)}\n\nUser says: {user_text}"


def _notify_hyper_office(
    agent_id: str,
    state: str,
    label: str = "",
    *,
    link_to: str | None = None,
    role: str | None = None,
    text: str | None = None,
    source: str = "Jarvis RK800 App",
) -> None:
    """Fire-and-forget real-time activity sync to Hyper Agent Office (port 3030)."""
    payload = {
        "agent_id": agent_id,
        "state": state,
        "label": label,
        "link_to": link_to,
        "role": role,
        "text": text,
        "source": source,
    }

    def _send() -> None:
        try:
            url = os.environ.get("HYPER_OFFICE_URL", "http://127.0.0.1:3030").rstrip("/") + "/api/events/activity"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=0.5).read()
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


@app.post("/api/chat")
async def api_chat(request: Request, token: str | None = Query(default=None)):
    """Native Android Chat endpoint — pinned to Jarvis's ONE OpenCode session."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    txt = str((body or {}).get("text") or "").strip()
    if not txt:
        return JSONResponse({"error": "empty text"}, status_code=400)
    lang = deterministic._lang(txt)
    _notify_hyper_office("jarvis", "thinking", "Jarvis → OpenCode", link_to="opencode-dev", role="user", text=txt)

    fast = await _execute_fast_intent(txt, lang)
    if fast is not None:
        spoken, out_lang = fast
        _notify_hyper_office("jarvis", "replying", "Replying…", role="assistant", text=spoken)
        _notify_hyper_office("jarvis", "idle", "", link_to="opencode-dev")
        return JSONResponse({
            "ok": True,
            "user_text": txt,
            "reply": spoken,
            "lang": out_lang,
            "session_id": oc_brain.load_shared_session_id() or "",
        })

    loop = asyncio.get_running_loop()
    reply = await loop.run_in_executor(None, lambda: _ROUTER.answer(txt, lang=lang))
    fallback = (
        "عذراً، تعذّر الوصول لنموذج الذكاء الاصطناعي حالياً."
        if lang == "ar"
        else "Sorry, the AI brain could not be reached right now."
    )
    spoken = (reply.text or "").strip() if reply.ok else fallback
    out_lang = tts.detect_speech_lang(spoken, fallback=lang)
    _notify_hyper_office("jarvis", "replying", "Replying…", link_to="opencode-dev", role="assistant", text=spoken)
    _notify_hyper_office("jarvis", "idle", "", link_to="opencode-dev")
    return JSONResponse({
        "ok": bool(reply.ok),
        "user_text": txt,
        "reply": spoken,
        "lang": out_lang,
        "session_id": oc_brain.load_shared_session_id() or "",
    })


@app.post("/api/call/pickup")
async def api_call_pickup(
    token: str | None = Query(default=None),
    lang: str | None = Query(default=None),
    incoming: int = Query(default=0),
    call_id: str | None = Query(default=None),
    reason: str | None = Query(default=None),
):
    """Native Android Call pickup — instant pre-synthesized Movie J.A.R.V.I.S. greeting (NEVER silent!)."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    want = (lang or "").strip().lower()

    if incoming == 1:
        # Wait briefly if pre-synthesis started during ring is still finishing
        ev = _INCOMING_GREETING_EVENT
        with _INCOMING_LOCK:
            cur = dict(_INCOMING_CALL)
        matches_cur = bool(cur.get("call_id")) and (
            not call_id or cur.get("call_id") == call_id
        )
        if matches_cur and ev is not None and not ev.is_set():
            try:
                await asyncio.wait_for(ev.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass
            with _INCOMING_LOCK:
                cur = dict(_INCOMING_CALL)

        if matches_cur and cur.get("greeting_wav_b64"):
            return JSONResponse({
                "ok": True,
                "cached": True,
                "text": cur.get("greeting_text") or cur.get("reason") or "",
                "lang": cur.get("greeting_lang") or "ar",
                "provider": cur.get("greeting_provider") or _SPEAKER._last_provider,
                "wav_b64": cur.get("greeting_wav_b64") or "",
            })

        eff_reason = (reason or cur.get("reason") or "").strip()
        is_alarm = bool(cur.get("is_alarm")) if matches_cur else False
        at_label = str(cur.get("at_label") or "") if matches_cur else ""
        g_lang = want if want in ("ar", "en") else tts.detect_speech_lang(eff_reason, fallback="ar")
        greeting, glang = _build_smart_jarvis_greeting(
            eff_reason, g_lang, is_alarm=is_alarm, at_label=at_label, incoming=True
        )
        wav_b = await asyncio.get_running_loop().run_in_executor(None, _synth_sentence_wav_sync, greeting, glang)
        return JSONResponse({
            "ok": True,
            "cached": False,
            "text": greeting,
            "lang": glang,
            "provider": _SPEAKER._last_provider,
            "wav_b64": base64.b64encode(wav_b).decode("ascii") if wav_b else "",
        })

    # Outgoing call pickup: warm natural contextual greeting
    eff_lang = want if want in ("ar", "en") else "ar"
    greeting, glang = _build_smart_jarvis_greeting("", eff_lang, incoming=False)
    wav_b = await asyncio.get_running_loop().run_in_executor(None, _synth_sentence_wav_sync, greeting, glang)
    return JSONResponse({
        "ok": True,
        "cached": False,
        "text": greeting,
        "lang": glang,
        "provider": _SPEAKER._last_provider,
        "wav_b64": base64.b64encode(wav_b).decode("ascii") if wav_b else "",
    })


@app.post("/api/call/transcribe")
async def api_call_transcribe(request: Request, token: str | None = Query(default=None)):
    """Native Android STT — accepts raw audio/wav bytes OR JSON {wav_b64}."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        body = await request.json()
        wav_bytes = base64.b64decode(str((body or {}).get("wav_b64") or ""))
    else:
        wav_bytes = await request.body()
    if not wav_bytes or len(wav_bytes) < 100:
        return JSONResponse({"ok": True, "empty": True, "text": "", "lang": "ar"})
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
    except Exception:
        # Also allow raw 16kHz s16le PCM directly
        pcm = wav_bytes
    audio_f32 = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2").astype(np.float32) / 32768.0
    cfg, _ = rkconfig.load()
    vcfg = cfg.get("voice", {})
    res = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: stt.transcribe(
            audio_f32,
            model_name=vcfg.get("stt_model", "small"),
            threads=int(vcfg.get("stt_threads", 6)),
            compute=vcfg.get("stt_compute", "int8"),
            allowed_languages=list(vcfg.get("languages", ["en", "ar"])),
            provider=str(vcfg.get("stt_provider", "groq")),
            groq_model=str(vcfg.get("stt_groq_model", "whisper-large-v3")),
        ),
    )
    txt = (res.get("text") or "").strip()
    lang = res.get("lang") or deterministic._lang(txt)
    if txt:
        _notify_hyper_office("jarvis", "listening", "Listening…", source="Jarvis RK800 Call")
    return JSONResponse({
        "ok": True,
        "empty": not bool(txt),
        "text": txt,
        "lang": lang,
        "provider": res.get("provider", ""),
    })


@app.post("/api/call/reply")
async def api_call_reply(request: Request, token: str | None = Query(default=None)):
    """Native Android Call Turn — deterministic fast-path OR movie-level J.A.R.V.I.S. live call AI + cloud-first TTS."""
    if not _check_token(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    txt = str((body or {}).get("text") or "").strip()
    lang = str((body or {}).get("lang") or "") or deterministic._lang(txt)
    if not txt:
        return JSONResponse({"error": "empty text"}, status_code=400)
    loop = asyncio.get_running_loop()
    _notify_hyper_office("jarvis", "thinking", "Jarvis → OpenCode", link_to="opencode-dev", role="user", text=txt, source="Jarvis RK800 Call")

    # 1) Fast deterministic intents (wake-up alarms, callbacks, time, date, sysinfo, volume, media)
    fast = await _execute_fast_intent(txt, lang)
    if fast is not None:
        spoken, out_lang = fast
        wav_b = await loop.run_in_executor(None, _synth_sentence_wav_sync, spoken[:600], out_lang)
        _notify_hyper_office("jarvis", "replying", "Speaking…", role="assistant", text=spoken, source="Jarvis RK800 Call")
        _notify_hyper_office("jarvis", "idle", "", link_to="opencode-dev", source="Jarvis RK800 Call")
        return JSONResponse({
            "ok": True,
            "fast_intent": True,
            "reply": spoken,
            "lang": out_lang,
            "provider": _SPEAKER._last_provider,
            "wav_b64": base64.b64encode(wav_b).decode("ascii") if wav_b else "",
        })

    # 2) Movie-level J.A.R.V.I.S. live voice brain:
    #    - For pure conversation / reasoning / briefings: ultra-fast Gemini 3 Flash -> Groq (<1.5s, flawless AR & EN!)
    #    - For desktop/browser/file/MCP tool actions OR fallback: full OpenCode Router
    raw_spoken = ""
    brain_used = "fallback"
    needs_tools = bool(_TOOL_ACTION_HINT_RE.search(txt))
    if not needs_tools:
        raw_spoken, brain_used = await loop.run_in_executor(None, _ask_fast_live_call_brain, txt, lang)
        if raw_spoken:
            _CONV.add_turn(txt, raw_spoken, source=brain_used, lang=lang)
    if not raw_spoken:
        framed = _build_live_call_prompt(txt, lang)
        reply = await loop.run_in_executor(None, lambda: _ROUTER.answer(framed, lang=lang))
        if reply.ok and (reply.text or "").strip():
            raw_spoken = reply.text.strip()
            brain_used = reply.source
        else:
            raw_spoken = (
                "عذراً، صار بطء لحظي بالاتصال، تقدر تعيدها؟"
                if lang == "ar"
                else "Sorry, quick hiccup on my end — could you say that again?"
            )
    spoken = tts.clean_for_speech(raw_spoken) or raw_spoken
    out_lang = tts.detect_speech_lang(spoken, fallback=lang)
    wav_b = await loop.run_in_executor(None, _synth_sentence_wav_sync, spoken[:600], out_lang)
    _notify_hyper_office("jarvis", "replying", "Speaking…", link_to="opencode-dev", role="assistant", text=spoken, source="Jarvis RK800 Call")
    _notify_hyper_office("jarvis", "idle", "", link_to="opencode-dev", source="Jarvis RK800 Call")
    return JSONResponse({
        "ok": True,
        "fast_intent": False,
        "reply": spoken,
        "lang": out_lang,
        "brain": brain_used,
        "provider": _SPEAKER._last_provider,
        "wav_b64": base64.b64encode(wav_b).decode("ascii") if wav_b else "",
    })


APP_HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover" />
<meta name="theme-color" content="#04070E" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="Jarvis RK800" />
<link rel="manifest" id="manifestLink" href="/manifest.json" />
<link rel="icon" type="image/png" href="/icon.png" />
<title>Jarvis RK 800</title>
<style>
  :root {
    --bg: #04070E; --bg2: #0A1224; --card: rgba(13, 22, 42, 0.86);
    --cyan: #00F0FF; --emerald: #00FFA6; --amber: #FFB830; --red: #FF3B5C;
    --text: #EFF9FF; --muted: #8BA3BC; --border: rgba(255,255,255,0.09);
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body {
    margin: 0; padding: 0; height: 100%; overflow: hidden;
    background: radial-gradient(circle at 50% 0%, #0D1E3A 0%, #04070E 65%);
    color: var(--text); font-family: system-ui, -apple-system, "Segoe UI", "Vazirmatn", sans-serif;
  }
  .app { display: flex; flex-direction: column; height: 100dvh; max-width: 540px; margin: 0 auto; position: relative; }

  /* Header */
  .hdr {
    display: flex; align-items: center; justify-content: space-between;
    padding: 12px 16px 10px; border-bottom: 1px solid var(--border);
    background: rgba(4, 7, 14, 0.78); backdrop-filter: blur(14px);
  }
  .hdr-brand { display: flex; align-items: center; gap: 10px; }
  .hdr-icon { width: 38px; height: 38px; border-radius: 12px; border: 1.5px solid rgba(0,240,255,0.45); box-shadow: 0 0 14px rgba(0,240,255,0.28); }
  .hdr-title { font-weight: 800; font-size: 15px; letter-spacing: 0.3px; color: #fff; line-height: 1.15; }
  .hdr-sub { font-size: 11px; color: var(--cyan); opacity: 0.92; display: flex; align-items: center; gap: 6px; margin-top: 2px; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 8px var(--emerald); display: inline-block; }
  .dot.off { background: var(--amber); box-shadow: 0 0 8px var(--amber); }
  .hdr-actions { display: flex; gap: 8px; }
  .icon-btn {
    width: 40px; height: 40px; border-radius: 12px; border: 1px solid var(--border);
    background: rgba(255,255,255,0.06); color: var(--text); font-size: 18px;
    display: flex; align-items: center; justify-content: center; cursor: pointer;
  }
  .icon-btn.call-quick { background: rgba(0,255,166,0.16); border-color: rgba(0,255,166,0.45); color: var(--emerald); }

  /* Pages */
  .page { flex: 1; display: none; flex-direction: column; overflow: hidden; }
  .page.active { display: flex; }

  /* Chat Page */
  .feed { flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 10px; }
  .msg-wrap { display: flex; flex-direction: column; max-width: 86%; gap: 4px; }
  .msg-wrap.user { align-self: flex-start; }
  .msg-wrap.jarvis { align-self: flex-end; }
  .bubble {
    padding: 10px 14px; border-radius: 18px; font-size: 14.5px; line-height: 1.55;
    word-wrap: break-word; white-space: pre-wrap;
  }
  .msg-wrap.user .bubble { background: linear-gradient(135deg, rgba(0,255,166,0.20), rgba(0,200,255,0.14)); border: 1px solid rgba(0,255,166,0.34); border-bottom-right-radius: 5px; }
  .msg-wrap.jarvis .bubble { background: var(--card); border: 1px solid rgba(0,240,255,0.26); border-bottom-left-radius: 5px; }
  .msg-tools { display: flex; gap: 8px; align-items: center; padding: 0 4px; }
  .play-mini {
    background: none; border: 0; color: var(--cyan); font-size: 12px; cursor: pointer; padding: 2px 6px;
    border-radius: 8px; background: rgba(0,240,255,0.10);
  }
  .composer {
    display: flex; gap: 8px; padding: 10px 12px; border-top: 1px solid var(--border);
    background: rgba(6, 11, 22, 0.92);
  }
  .composer input {
    flex: 1; background: rgba(16, 26, 48, 0.92); border: 1px solid rgba(255,255,255,0.12);
    border-radius: 16px; padding: 11px 14px; color: #fff; font-size: 14.5px; outline: none;
  }
  .composer input:focus { border-color: var(--cyan); }
  .send-btn {
    padding: 0 18px; border-radius: 16px; border: 0; font-weight: 800; font-size: 14px;
    background: linear-gradient(135deg, var(--cyan), var(--emerald)); color: #03131E; cursor: pointer;
  }

  /* Calls Page */
  .call-stage {
    flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: space-between;
    padding: 24px 20px 18px; text-align: center;
  }
  .radar-wrap { position: relative; width: 250px; height: 170px; display: flex; align-items: center; justify-content: center; margin-top: 10px; }
  .ring {
    position: absolute; border-radius: 44px; border: 2px solid var(--cyan); opacity: 0; pointer-events: none;
    width: 224px; height: 126px;
  }
  .radar-wrap.dialing .ring, .radar-wrap.ringing .ring { animation: pulseRing 1.8s ease-out infinite; }
  .radar-wrap.dialing .ring.r2, .radar-wrap.ringing .ring.r2 { animation-delay: 0.9s; }
  @keyframes pulseRing {
    0% { transform: scale(1); opacity: 0.72; }
    100% { transform: scale(1.36); opacity: 0; }
  }
  .visor {
    width: 220px; height: 122px; border-radius: 36px; z-index: 2;
    background: linear-gradient(180deg, #081020 0%, #02050B 100%);
    border: 2px solid rgba(0,240,255,0.50);
    box-shadow: 0 0 40px rgba(0,240,255,0.22), inset 0 0 24px rgba(0,240,255,0.12);
    display: flex; align-items: center; justify-content: center; gap: 30px; transition: all 0.22s;
  }
  .visor.dialing   { border-color: var(--amber); box-shadow: 0 0 44px rgba(255,184,48,0.34); }
  .visor.listening { border-color: var(--emerald); box-shadow: 0 0 44px rgba(0,255,166,0.34); }
  .visor.thinking  { border-color: var(--amber); box-shadow: 0 0 42px rgba(255,184,48,0.32); }
  .visor.speaking  { border-color: var(--cyan); box-shadow: 0 0 54px rgba(0,240,255,0.48); }
  .eye {
    width: 48px; height: 60px; border-radius: 22px; background: var(--cyan);
    box-shadow: 0 0 22px var(--cyan); position: relative; transition: all 0.15s ease;
  }
  .eye::after { content: ""; position: absolute; top: 9px; left: 10px; width: 12px; height: 12px; border-radius: 50%; background: rgba(255,255,255,0.8); }
  .visor.dialing   .eye { background: var(--amber); box-shadow: 0 0 22px var(--amber); height: 46px; }
  .visor.listening .eye { background: var(--emerald); box-shadow: 0 0 26px var(--emerald); height: 64px; }
  .visor.thinking  .eye { background: var(--amber); box-shadow: 0 0 22px var(--amber); height: 34px; }

  .call-name { font-size: 22px; font-weight: 800; letter-spacing: 0.4px; margin-top: 6px; }
  .call-timer { font-size: 15px; font-weight: 700; color: var(--cyan); min-height: 22px; margin-top: 4px; direction: ltr; }
  .call-caption {
    margin-top: 10px; width: 100%; min-height: 58px; max-height: 110px; overflow-y: auto;
    padding: 10px 14px; border-radius: 16px; background: rgba(13, 22, 42, 0.72);
    border: 1px solid var(--border); font-size: 14px; color: #DDF4FF; line-height: 1.5;
  }
  .call-controls { display: flex; align-items: center; justify-content: center; gap: 18px; width: 100%; padding: 8px 0; }
  .cbtn {
    width: 60px; height: 60px; border-radius: 50%; border: 1px solid var(--border);
    background: rgba(255,255,255,0.08); color: #fff; font-size: 22px;
    display: flex; align-items: center; justify-content: center; cursor: pointer; transition: transform 0.12s;
  }
  .cbtn:active { transform: scale(0.92); }
  .cbtn.muted { background: rgba(255,59,92,0.28); border-color: rgba(255,59,92,0.6); color: #FF9EB0; }
  .cbtn-main {
    width: 78px; height: 78px; font-size: 30px; border: 0;
    background: linear-gradient(135deg, #00FFA6, #00D2FF); color: #031520;
    box-shadow: 0 0 32px rgba(0,255,166,0.45);
  }
  .cbtn-main.hangup {
    background: linear-gradient(135deg, #FF3B5C, #FF6436); color: #fff;
    box-shadow: 0 0 32px rgba(255,59,92,0.50);
  }
  .test-ring-btn {
    background: rgba(0,240,255,0.10); border: 1px solid rgba(0,240,255,0.32); color: var(--cyan);
    padding: 8px 16px; border-radius: 999px; font-size: 12.5px; font-weight: 600; cursor: pointer;
  }

  /* Bottom Navigation — ONLY Chat & Calls */
  .nav {
    display: grid; grid-template-columns: 1fr 1fr; border-top: 1px solid var(--border);
    background: rgba(5, 9, 18, 0.96); padding-bottom: env(safe-area-inset-bottom, 0px);
  }
  .nav button {
    border: 0; background: none; color: var(--muted); padding: 11px 0 12px;
    display: flex; flex-direction: column; align-items: center; gap: 3px;
    font-size: 12.5px; font-weight: 700; cursor: pointer;
  }
  .nav button .ni { font-size: 20px; }
  .nav button.active { color: var(--cyan); position: relative; }
  .nav button.active::before {
    content: ""; position: absolute; top: 0; left: 26%; right: 26%; height: 2.5px;
    background: var(--cyan); border-radius: 0 0 4px 4px; box-shadow: 0 0 10px var(--cyan);
  }

  /* Full-Screen Incoming Call Ringing Overlay */
  .incoming-overlay {
    position: fixed; inset: 0; z-index: 999; display: none; flex-direction: column;
    align-items: center; justify-content: space-between; padding: 64px 24px 56px;
    background: radial-gradient(circle at 50% 25%, #0D2A4A 0%, #030712 72%);
    text-align: center;
  }
  .incoming-overlay.show { display: flex; }
  .inc-badge { padding: 6px 16px; border-radius: 999px; background: rgba(0,255,166,0.16); border: 1px solid var(--emerald); color: var(--emerald); font-weight: 700; font-size: 13px; }
  .inc-reason { margin-top: 14px; font-size: 16px; color: #DDF6FF; max-width: 340px; line-height: 1.5; }
  .inc-actions { display: flex; gap: 46px; align-items: center; }
  .inc-btn {
    width: 78px; height: 78px; border-radius: 50%; border: 0; font-size: 32px; cursor: pointer;
    display: flex; align-items: center; justify-content: center; color: #fff;
  }
  .inc-btn.answer { background: linear-gradient(135deg, #00E676, #00FFA6); color: #032014; box-shadow: 0 0 34px rgba(0,255,166,0.55); animation: bounceAns 1.2s infinite; }
  .inc-btn.decline { background: linear-gradient(135deg, #FF3B5C, #D91E41); box-shadow: 0 0 28px rgba(255,59,92,0.48); }
  @keyframes bounceAns { 0%,100% { transform: scale(1); } 50% { transform: scale(1.09); } }
</style>
</head>
<body>
<div class="app">
  <div class="hdr">
    <div class="hdr-brand">
      <img class="hdr-icon" src="/icon.png" alt="RK800" />
      <div>
        <div class="hdr-title">Jarvis RK 800</div>
        <div class="hdr-sub"><span class="dot" id="connDot"></span><span id="connLabel">متصل · جلسة OpenCode الواحدة</span></div>
      </div>
    </div>
    <div class="hdr-actions">
      <button class="icon-btn call-quick" id="quickCallBtn" title="اتصال سريع بـ Jarvis">📞</button>
    </div>
  </div>

  <!-- TAB 1: CHAT -->
  <div class="page active" id="pageChat">
    <div class="feed" id="feed"></div>
    <div class="composer">
      <input id="chatInput" type="text" placeholder="احكي مع Jarvis RK800…" />
      <button class="send-btn" id="chatSend">إرسال</button>
    </div>
  </div>

  <!-- TAB 2: CALLS -->
  <div class="page" id="pageCall">
    <div class="call-stage">
      <div>
        <div class="radar-wrap" id="radarWrap">
          <div class="ring"></div>
          <div class="ring r2"></div>
          <div class="visor" id="visor">
            <div class="eye" id="eyeL"></div>
            <div class="eye" id="eyeR"></div>
          </div>
        </div>
        <div class="call-name">Jarvis RK800</div>
        <div class="call-timer" id="callTimer">جاهز للمكالمة الصوتية</div>
      </div>

      <div class="call-caption" id="callCaption">اضغط 📞 للاتصال بـ Jarvis — سيصدر صوت الرنين ثم يرد عليك بصوت Enceladus، وتقدر تقاطعه بنص الكلام!</div>

      <div style="width:100%;display:flex;flex-direction:column;align-items:center;gap:14px;">
        <div class="call-controls">
          <button class="cbtn" id="muteBtn" title="كتم المايك">🎙️</button>
          <button class="cbtn cbtn-main" id="callBtn" title="اتصال / إنهاء">📞</button>
          <button class="cbtn" id="cutBtn" title="مقاطعة جارفس">✋</button>
        </div>
        <button class="test-ring-btn" id="testRingBtn">🔔 تجربة رنة مكالمة واردة من Jarvis</button>
      </div>
    </div>
  </div>

  <!-- Bottom Tabs: ONLY Chat & Calls -->
  <div class="nav">
    <button class="active" id="tabChat"><span class="ni">💬</span><span>المحادثة</span></button>
    <button id="tabCall"><span class="ni">📞</span><span>المكالمات</span></button>
  </div>

  <!-- Full-Screen Incoming Call Overlay -->
  <div class="incoming-overlay" id="incomingOverlay">
    <div class="inc-badge">📞 مكالمة واردة · Incoming Call</div>
    <div>
      <div class="radar-wrap ringing" style="margin:0 auto;">
        <div class="ring"></div>
        <div class="ring r2"></div>
        <div class="visor speaking"><div class="eye"></div><div class="eye"></div></div>
      </div>
      <div class="call-name" style="margin-top:16px;font-size:26px;">Jarvis RK800</div>
      <div class="inc-reason" id="incReason">جارفس يتصل بك الآن…</div>
    </div>
    <div class="inc-actions">
      <button class="inc-btn decline" id="incDecline" title="رفض">📵</button>
      <button class="inc-btn answer" id="incAnswer" title="رد">📞</button>
    </div>
  </div>
</div>

<script>
const params = new URLSearchParams(location.search);
const TOKEN = params.get("token") || "";
const INCOMING_PARAM = params.get("incoming") === "1";
const REASON_PARAM = params.get("reason") || "";
const AUTO_ANSWER = params.get("autoanswer") === "1";

document.getElementById("manifestLink").href = `/manifest.json?token=${encodeURIComponent(TOKEN)}`;

const feed = document.getElementById("feed");
const chatInput = document.getElementById("chatInput");
const connDot = document.getElementById("connDot");
const connLabel = document.getElementById("connLabel");
const radarWrap = document.getElementById("radarWrap");
const visor = document.getElementById("visor");
const eyeL = document.getElementById("eyeL");
const eyeR = document.getElementById("eyeR");
const callTimer = document.getElementById("callTimer");
const callCaption = document.getElementById("callCaption");
const callBtn = document.getElementById("callBtn");
const muteBtn = document.getElementById("muteBtn");
const cutBtn = document.getElementById("cutBtn");
const incomingOverlay = document.getElementById("incomingOverlay");
const incReason = document.getElementById("incReason");

// Tab Switching
function switchTab(which) {
  const isCall = which === "call";
  document.getElementById("pageChat").classList.toggle("active", !isCall);
  document.getElementById("pageCall").classList.toggle("active", isCall);
  document.getElementById("tabChat").classList.toggle("active", !isCall);
  document.getElementById("tabCall").classList.toggle("active", isCall);
}
document.getElementById("tabChat").onclick = () => switchTab("chat");
document.getElementById("tabCall").onclick = () => switchTab("call");
document.getElementById("quickCallBtn").onclick = () => { switchTab("call"); if (!inCall && !dialing) startOutgoingCall(); };

// Shared Tone Synth (Dialing "تن تن" ringback + Pickup chime + Incoming Melodic Ringtone!)
let toneCtx = null;
let ringTimer = null;
let dialTimer = null;
function ensureToneCtx() {
  if (!toneCtx) toneCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (toneCtx.state === "suspended") toneCtx.resume().catch(() => {});
  return toneCtx;
}

function playBeepPair(f1, f2, durSec, gainVal) {
  const ctx = ensureToneCtx();
  const now = ctx.currentTime;
  const g = ctx.createGain();
  g.gain.setValueAtTime(0.001, now);
  g.gain.linearRampToValueAtTime(gainVal, now + 0.02);
  g.gain.setValueAtTime(gainVal, now + durSec - 0.04);
  g.gain.linearRampToValueAtTime(0.001, now + durSec);
  g.connect(ctx.destination);
  for (const f of [f1, f2]) {
    const o = ctx.createOscillator();
    o.type = "sine"; o.frequency.value = f;
    o.connect(g); o.start(now); o.stop(now + durSec + 0.02);
  }
}

function startDialingTone() {
  stopDialingTone();
  // Realistic phone ringback: "توووت… توووت…" (440 + 480 Hz dual-tone)
  const burst = () => {
    playBeepPair(440, 480, 0.38, 0.14);
    setTimeout(() => { if (dialing) playBeepPair(440, 480, 0.38, 0.14); }, 520);
  };
  burst();
  dialTimer = setInterval(burst, 2100);
}
function stopDialingTone() {
  if (dialTimer) { clearInterval(dialTimer); dialTimer = null; }
}

function playPickupChime() {
  const ctx = ensureToneCtx();
  const now = ctx.currentTime;
  [523.25, 783.99].forEach((freq, i) => {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = "triangle"; o.frequency.value = freq;
    g.gain.setValueAtTime(0.001, now + i * 0.08);
    g.gain.linearRampToValueAtTime(0.18, now + i * 0.08 + 0.02);
    g.gain.exponentialRampToValueAtTime(0.001, now + i * 0.08 + 0.28);
    o.connect(g); g.connect(ctx.destination);
    o.start(now + i * 0.08); o.stop(now + i * 0.08 + 0.30);
  });
}

function startIncomingRingtone() {
  stopIncomingRingtone();
  // Melodic futuristic RK-800 ringtone arpeggio + Android vibration!
  const phrase = () => {
    const ctx = ensureToneCtx();
    const notes = [587.33, 739.99, 880.0, 1174.66, 880.0, 1174.66];
    const now = ctx.currentTime;
    notes.forEach((f, idx) => {
      const t = now + idx * 0.13;
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.type = "sine"; o.frequency.value = f;
      g.gain.setValueAtTime(0.001, t);
      g.gain.linearRampToValueAtTime(0.22, t + 0.02);
      g.gain.exponentialRampToValueAtTime(0.001, t + 0.24);
      o.connect(g); g.connect(ctx.destination);
      o.start(t); o.stop(t + 0.26);
    });
    if (navigator.vibrate) navigator.vibrate([450, 250, 450]);
  };
  phrase();
  ringTimer = setInterval(phrase, 2000);
}
function stopIncomingRingtone() {
  if (ringTimer) { clearInterval(ringTimer); ringTimer = null; }
  if (navigator.vibrate) navigator.vibrate(0);
  try { if (window.JarvisAndroid && window.JarvisAndroid.stopRingtone) window.JarvisAndroid.stopRingtone(); } catch (e) {}
}

// Chat message rendering
function addBubble(role, text) {
  const wrap = document.createElement("div");
  wrap.className = "msg-wrap " + (role === "user" ? "user" : "jarvis");
  const b = document.createElement("div");
  b.className = "bubble";
  b.textContent = text;
  wrap.appendChild(b);
  if (role !== "user") {
    const tools = document.createElement("div");
    tools.className = "msg-tools";
    const btn = document.createElement("button");
    btn.className = "play-mini";
    btn.textContent = "🔊 اسمع بصوت Enceladus";
    btn.onclick = async () => {
      btn.textContent = "⏳…";
      try {
        const r = await fetch(`/api/speak?token=${encodeURIComponent(TOKEN)}`, {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ text })
        });
        const d = await r.json();
        if (d.wav_b64) {
          stopPlayback(false);
          audioQueue.push(d.wav_b64);
          playNextAudio();
        }
      } finally { btn.textContent = "🔊 اسمع بصوت Enceladus"; }
    };
    tools.appendChild(btn);
    wrap.appendChild(tools);
  }
  feed.appendChild(wrap);
  feed.scrollTop = feed.scrollHeight;
}

async function loadHistory() {
  try {
    const r = await fetch(`/api/history?token=${encodeURIComponent(TOKEN)}&limit=28`);
    const d = await r.json();
    if (d.ok && Array.isArray(d.messages)) {
      feed.innerHTML = "";
      if (d.messages.length === 0) {
        addBubble("jarvis", "أهلاً! نحن الآن على جلستك الواحدة المرتبطة بـ OpenCode. تقدر تحكي معي هنا أو تتصل فيني مباشرة من تبويب المكالمات 📞");
      } else {
        for (const m of d.messages) addBubble(m.role, m.text);
      }
    }
  } catch (e) {}
}

// WebSocket & Live Call Engine
let ws = null;
let inCall = false;
let dialing = false;
let micMuted = false;
let audioCtx = null;
let mediaStream = null;
let processor = null;
let audioQueue = [];
let currentAudio = null;
let isSpeaking = false;
let callStartTs = 0;
let timerInt = null;
let pendingIncoming = null;

// Full-duplex VAD & Barge-In
let speakingUser = false;
let pcmChunks = [];
let preRoll = [];
let silenceFrames = 0;
let voiceFrames = 0;
let bargeFrames = 0;
let ambient = 0.012;

function setCallVisual(mode, caption) {
  visor.className = "visor " + (mode || "");
  radarWrap.className = "radar-wrap " + (mode === "dialing" ? "dialing" : "");
  if (caption) callCaption.textContent = caption;
}

function updateCallClock() {
  if (!inCall) return;
  const s = Math.max(0, Math.floor((Date.now() - callStartTs) / 1000));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  callTimer.textContent = `${mm}:${ss} · متصل الآن ●`;
}

function stopPlayback(notifyServer) {
  audioQueue = [];
  if (currentAudio) {
    try { currentAudio.pause(); currentAudio.src = ""; } catch (e) {}
    currentAudio = null;
  }
  isSpeaking = false;
  if (notifyServer && ws && ws.readyState === 1) {
    ws.send(JSON.stringify({ type: "interrupt" }));
  }
}

function playNextAudio() {
  if (currentAudio || audioQueue.length === 0) {
    if (!currentAudio && audioQueue.length === 0 && inCall) {
      isSpeaking = false;
      setCallVisual("listening", "أسمعك… تكلّم مباشرة");
    }
    return;
  }
  const b64 = audioQueue.shift();
  const audio = new Audio("data:audio/wav;base64," + b64);
  currentAudio = audio;
  isSpeaking = true;
  if (inCall) setCallVisual("speaking");
  audio.onended = () => { currentAudio = null; playNextAudio(); };
  audio.onerror = () => { currentAudio = null; playNextAudio(); };
  audio.play().catch(() => { currentAudio = null; playNextAudio(); });
}

function showIncomingCallUI(callObj) {
  if (inCall) return;
  pendingIncoming = callObj;
  incReason.textContent = callObj.reason || "جارفس يتصل بك الآن…";
  incomingOverlay.classList.add("show");
  startIncomingRingtone();
}
function hideIncomingCallUI() {
  incomingOverlay.classList.remove("show");
  stopIncomingRingtone();
}

function connectWS() {
  return new Promise((resolve) => {
    if (ws && ws.readyState === 1) return resolve();
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
    ws.onopen = () => {
      connDot.classList.remove("off");
      connLabel.textContent = "متصل · جلسة OpenCode الواحدة";
      resolve();
    };
    ws.onclose = () => {
      connDot.classList.add("off");
      connLabel.textContent = "جاري إعادة الاتصال…";
      setTimeout(() => connectWS(), 3000);
    };
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "incoming_call") {
        showIncomingCallUI(msg);
      } else if (msg.type === "call_ended_ring") {
        hideIncomingCallUI();
      } else if (msg.type === "transcript") {
        addBubble(msg.role, msg.text);
        if (inCall) callCaption.textContent = (msg.role === "user" ? "أنت: " : "Jarvis: ") + msg.text;
      } else if (msg.type === "status") {
        if (inCall) setCallVisual(msg.mode || "", msg.text || "");
      } else if (msg.type === "audio" && msg.wav_b64) {
        if (inCall || msg.forcePlay) {
          audioQueue.push(msg.wav_b64);
          playNextAudio();
        }
      } else if (msg.type === "error") {
        addBubble("jarvis", "⚠ " + msg.error);
      }
    };
  });
}

function downsampleTo16k(f32, inRate) {
  if (inRate === 16000) return f32;
  // Proper anti-aliased box-averaging downsampler (prevents high-frequency aliasing noise on 48kHz phone mics)
  const ratio = inRate / 16000;
  const outLen = Math.floor(f32.length / ratio);
  const out = new Float32Array(outLen);
  let offsetResult = 0;
  let offsetBuffer = 0;
  while (offsetResult < outLen) {
    const nextOffset = Math.min(f32.length, Math.round((offsetResult + 1) * ratio));
    let accum = 0, count = 0;
    for (let i = offsetBuffer; i < nextOffset; i++) {
      accum += f32[i];
      count++;
    }
    out[offsetResult] = count > 0 ? (accum / count) : 0;
    offsetResult++;
    offsetBuffer = nextOffset;
  }
  return out;
}

function encodeWav16k(chunks) {
  let total = 0; for (const c of chunks) total += c.length;
  const buf = new ArrayBuffer(44 + total * 2);
  const v = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  w(0, "RIFF"); v.setUint32(4, 36 + total * 2, true); w(8, "WAVE");
  w(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, 16000, true); v.setUint32(28, 32000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  w(36, "data"); v.setUint32(40, total * 2, true);
  let off = 44;
  for (const c of chunks) {
    for (let i = 0; i < c.length; i++, off += 2) {
      const s = Math.max(-1, Math.min(1, c[i]));
      v.setInt16(off, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
    }
  }
  const bytes = new Uint8Array(buf);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

async function openMicStream() {
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 }
  });
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  const src = audioCtx.createMediaStreamSource(mediaStream);
  processor = audioCtx.createScriptProcessor(2048, 1, 1);
  src.connect(processor);
  processor.connect(audioCtx.destination);

  processor.onaudioprocess = (ev) => {
    if (!inCall || micMuted) return;
    const pcm16k = downsampleTo16k(ev.inputBuffer.getChannelData(0), audioCtx.sampleRate);
    let sum = 0; for (let i = 0; i < pcm16k.length; i++) sum += pcm16k[i] * pcm16k[i];
    const rms = Math.sqrt(sum / pcm16k.length);
    const sc = Math.min(1.22, 1 + rms * 2.4);
    eyeL.style.transform = `scaleY(${sc.toFixed(2)})`;
    eyeR.style.transform = `scaleY(${sc.toFixed(2)})`;

    preRoll.push(pcm16k);
    if (preRoll.length > 6) preRoll.shift();

    // Instant Barge-In!
    if (isSpeaking) {
      if (rms > Math.max(ambient * 3.2, 0.048)) {
        bargeFrames++;
        if (bargeFrames >= 3) {
          stopPlayback(true);
          speakingUser = true;
          pcmChunks = preRoll.slice();
          silenceFrames = 0; bargeFrames = 0;
          setCallVisual("listening", "قاطعته — أسمعك الآن!");
        }
      } else bargeFrames = 0;
      return;
    }

    const startTh = Math.max(ambient * 2.6, 0.024);
    const endTh = Math.max(ambient * 1.9, 0.017);
    if (!speakingUser) {
      if (rms > startTh) {
        voiceFrames++;
        if (voiceFrames >= 2) {
          speakingUser = true; pcmChunks = preRoll.slice(); silenceFrames = 0;
          setCallVisual("listening", "عم أسمعك…");
        }
      } else {
        voiceFrames = 0;
        ambient = Math.min(0.035, ambient * 0.94 + Math.min(rms, 0.035) * 0.06);
      }
    } else {
      pcmChunks.push(pcm16k);
      if (rms > endTh) silenceFrames = 0;
      else {
        silenceFrames++;
        // ~760 ms natural pause before sending speech (avoids cutting sentences mid-word!)
        if (silenceFrames >= 18 || pcmChunks.length > 340) {
          const wav_b64 = encodeWav16k(pcmChunks);
          speakingUser = false; pcmChunks = []; voiceFrames = 0; silenceFrames = 0;
          if (ws && ws.readyState === 1) {
            setCallVisual("thinking", "Jarvis يفكّر…");
            ws.send(JSON.stringify({ type: "audio", wav_b64 }));
          }
        }
      }
    }
  };
}

async function startOutgoingCall() {
  if (inCall || dialing) return;
  try {
    ensureToneCtx();
    dialing = true;
    callBtn.classList.add("hangup");
    callBtn.textContent = "📵";
    callTimer.textContent = "Dialing… جاري الاتصال";
    setCallVisual("dialing", "📞 تن… تن… جاري الاتصال بـ Jarvis RK800…");
    startDialingTone();

    await connectWS();
    await openMicStream();

    // Let realistic "تن تن" dialing ring ~2.2 seconds before Jarvis picks up!
    await new Promise(r => setTimeout(r, 2200));
    if (!dialing) return;

    stopDialingTone();
    playPickupChime();
    dialing = false;
    inCall = true;
    callStartTs = Date.now();
    updateCallClock();
    timerInt = setInterval(updateCallClock, 1000);
    setCallVisual("speaking", "Jarvis رد على المكالمة…");

    // Server immediately replies with cached Enceladus pickup greeting ("Hey! What's up?")
    ws.send(JSON.stringify({ type: "dial_pickup" }));
  } catch (err) {
    endCall();
    callCaption.textContent = "تعذّر فتح المايك: " + err.message;
  }
}

async function answerIncomingCall(callObj) {
  hideIncomingCallUI();
  switchTab("call");
  if (callObj && callObj.call_id) {
    fetch(`/api/call_ack?token=${encodeURIComponent(TOKEN)}`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ call_id: callObj.call_id, action: "answered" })
    }).catch(() => {});
  }
  try {
    ensureToneCtx();
    playPickupChime();
    await connectWS();
    await openMicStream();
    inCall = true;
    callBtn.classList.add("hangup");
    callBtn.textContent = "📵";
    callStartTs = Date.now();
    updateCallClock();
    timerInt = setInterval(updateCallClock, 1000);
    setCallVisual("speaking", "تم الرد على Jarvis…");
    ws.send(JSON.stringify({ type: "incoming_ack", reason: (callObj && callObj.reason) || "ألو، أنا جارفس!" }));
  } catch (err) {
    endCall();
    callCaption.textContent = "تعذّر الرد: " + err.message;
  }
}

function endCall() {
  dialing = false;
  inCall = false;
  stopDialingTone();
  stopIncomingRingtone();
  stopPlayback(true);
  if (timerInt) { clearInterval(timerInt); timerInt = null; }
  if (processor) { try { processor.disconnect(); } catch (e) {} processor = null; }
  if (audioCtx) { try { audioCtx.close(); } catch (e) {} audioCtx = null; }
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  callBtn.classList.remove("hangup");
  callBtn.textContent = "📞";
  eyeL.style.transform = ""; eyeR.style.transform = "";
  callTimer.textContent = "جاهز للمكالمة الصوتية";
  setCallVisual("", "تم إنهاء المكالمة — اضغط 📞 للاتصال مجدداً");
}

callBtn.onclick = () => (inCall || dialing) ? endCall() : startOutgoingCall();
muteBtn.onclick = () => {
  micMuted = !micMuted;
  muteBtn.classList.toggle("muted", micMuted);
  muteBtn.textContent = micMuted ? "🔇" : "🎙️";
};
cutBtn.onclick = () => { stopPlayback(true); if (inCall) setCallVisual("listening", "قاطعته — تفضل"); };
visor.onclick = () => { if (isSpeaking) { stopPlayback(true); setCallVisual("listening", "قاطعته — تفضل"); } };

document.getElementById("incAnswer").onclick = () => answerIncomingCall(pendingIncoming);
document.getElementById("incDecline").onclick = () => {
  const cid = pendingIncoming ? pendingIncoming.call_id : "";
  hideIncomingCallUI();
  if (cid) {
    fetch(`/api/call_ack?token=${encodeURIComponent(TOKEN)}`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ call_id: cid, action: "declined" })
    }).catch(() => {});
  }
};
document.getElementById("testRingBtn").onclick = () => {
  ensureToneCtx();
  const demoMsg = "يا هلا! هذه تجربة رنة مكالمة واردة من Jarvis RK800 — اضغط رد لتسمعني!";
  if (window.JarvisAndroid && window.JarvisAndroid.triggerNativeRing) {
    window.JarvisAndroid.triggerNativeRing(demoMsg);
  } else {
    showIncomingCallUI({ call_id: "demo", reason: demoMsg });
  }
};

// Chat send
async function sendChatText() {
  const txt = chatInput.value.trim();
  if (!txt) return;
  chatInput.value = "";
  await connectWS();
  ws.send(JSON.stringify({ type: "chat_text", text: txt }));
}
document.getElementById("chatSend").onclick = sendChatText;
chatInput.addEventListener("keydown", (e) => { if (e.key === "Enter") sendChatText(); });

// Boot
loadHistory();
connectWS().then(() => {
  if (INCOMING_PARAM && REASON_PARAM) {
    const obj = { call_id: "url", reason: REASON_PARAM };
    if (AUTO_ANSWER) answerIncomingCall(obj);
    else showIncomingCallUI(obj);
  }
});
</script>
</body>
</html>
"""


@app.get("/")
def index(token: str | None = Query(default=None)):
    if not _check_token(token):
        return HTMLResponse("<h3>Unauthorized — open via Jarvis RK 800</h3>", status_code=401)
    return HTMLResponse(APP_HTML)


@app.websocket("/ws")
async def ws_call(websocket: WebSocket, token: str | None = Query(default=None)):
    if not _check_token(token):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    async with _WS_LOCK:
        _WS_CLIENTS.add(websocket)

    turn_cancel = threading.Event()
    turn_task: asyncio.Task | None = None

    async def handle_prompt(text: str, lang: str, *, speak_audio: bool = True) -> None:
        turn_cancel.clear()
        await websocket.send_json({"type": "transcript", "role": "user", "text": text})
        if speak_audio:
            await websocket.send_json({"type": "status", "mode": "thinking", "text": "Jarvis يعالج طلبك…"})

        loop = asyncio.get_running_loop()

        def _ask_sync():
            return _ROUTER.answer(text, lang=lang, cancel=turn_cancel)

        reply = await loop.run_in_executor(None, _ask_sync)
        if turn_cancel.is_set():
            return
        fallback = (
            "عذراً، تعذّر الوصول لنموذج الذكاء الاصطناعي حالياً."
            if lang == "ar"
            else "Sorry, I could not reach the AI engine right now."
        )
        spoken = (reply.text or "").strip() if reply.ok else fallback
        await websocket.send_json({"type": "transcript", "role": "jarvis", "text": spoken})

        if not speak_audio:
            return
        sentences = tts.split_sentences(spoken, max_len=200) or [spoken]
        for seq, sent in enumerate(sentences):
            if turn_cancel.is_set():
                return
            wav_bytes = await loop.run_in_executor(None, _synth_sentence_wav_sync, sent, lang)
            if turn_cancel.is_set():
                return
            if wav_bytes:
                await websocket.send_json({
                    "type": "audio",
                    "seq": seq,
                    "text": sent,
                    "wav_b64": base64.b64encode(wav_bytes).decode("ascii"),
                })

    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            mtype = str(msg.get("type") or "")

            if mtype == "interrupt":
                turn_cancel.set()
                if turn_task and not turn_task.done():
                    turn_task.cancel()
                await websocket.send_json({"type": "status", "mode": "listening", "text": "أسمعك…"})
                continue

            if mtype == "dial_pickup":
                greeting, glang = _build_smart_jarvis_greeting("", "ar", incoming=False)
                await websocket.send_json({"type": "transcript", "role": "jarvis", "text": greeting})
                wav_b = await asyncio.get_running_loop().run_in_executor(None, _synth_sentence_wav_sync, greeting, glang)
                if wav_b:
                    await websocket.send_json({"type": "audio", "seq": 0, "wav_b64": base64.b64encode(wav_b).decode("ascii")})
                continue

            if mtype == "incoming_ack":
                reason = str(msg.get("reason") or "")
                with _INCOMING_LOCK:
                    cur = dict(_INCOMING_CALL)
                if cur.get("greeting_wav_b64") and cur.get("greeting_text"):
                    await websocket.send_json({"type": "transcript", "role": "jarvis", "text": cur["greeting_text"]})
                    await websocket.send_json({"type": "audio", "seq": 0, "wav_b64": cur["greeting_wav_b64"]})
                else:
                    lang = tts.detect_speech_lang(reason, "ar")
                    greeting, glang = _build_smart_jarvis_greeting(reason, lang, incoming=True)
                    await websocket.send_json({"type": "transcript", "role": "jarvis", "text": greeting})
                    wav_b = await asyncio.get_running_loop().run_in_executor(None, _synth_sentence_wav_sync, greeting, glang)
                    if wav_b:
                        await websocket.send_json({"type": "audio", "seq": 0, "wav_b64": base64.b64encode(wav_b).decode("ascii")})
                continue

            if mtype in ("chat_text", "text"):
                txt = str(msg.get("text") or "").strip()
                if txt:
                    turn_cancel.set()
                    if turn_task and not turn_task.done():
                        turn_task.cancel()
                    lang = deterministic._lang(txt)
                    turn_task = asyncio.create_task(handle_prompt(txt, lang, speak_audio=(mtype == "text")))
                continue

            if mtype == "audio":
                wav_b64 = str(msg.get("wav_b64") or "")
                if not wav_b64:
                    continue
                wav_bytes = base64.b64decode(wav_b64)
                with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                    pcm = wf.readframes(wf.getnframes())
                audio_f32 = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                cfg, _ = rkconfig.load()
                vcfg = cfg.get("voice", {})
                res = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: stt.transcribe(
                        audio_f32,
                        model_name=vcfg.get("stt_model", "small"),
                        threads=int(vcfg.get("stt_threads", 6)),
                        compute=vcfg.get("stt_compute", "int8"),
                        allowed_languages=list(vcfg.get("languages", ["en", "ar"])),
                        provider=str(vcfg.get("stt_provider", "groq")),
                        groq_model=str(vcfg.get("stt_groq_model", "whisper-large-v3")),
                    ),
                )
                txt = (res.get("text") or "").strip()
                if not txt:
                    await websocket.send_json({"type": "status", "mode": "listening", "text": "أسمعك…"})
                    continue
                lang = res.get("lang") or deterministic._lang(txt)
                turn_cancel.set()
                if turn_task and not turn_task.done():
                    turn_task.cancel()
                turn_task = asyncio.create_task(handle_prompt(txt, lang, speak_audio=True))
    except WebSocketDisconnect:
        turn_cancel.set()
        if turn_task and not turn_task.done():
            turn_task.cancel()
    finally:
        async with _WS_LOCK:
            _WS_CLIENTS.discard(websocket)


def main() -> int:
    def _stop(_sig, _fr):
        _TUNNEL_STOP.set()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
