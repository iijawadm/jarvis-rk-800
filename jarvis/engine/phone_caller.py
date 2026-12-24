"""100% Free Dual-Channel Phone Caller for Jarvis RK 800.

Allows Jarvis to actively CALL the user's phone (Xiaomi 15 Ultra / any phone) for free:
1. Home Wi-Fi Loud Ring via GSConnect (GNOME D-Bus):
   - Rings the user's paired Android phone aloud (`findmyphone.ring`, bypasses silent!)
   - Pushes the live HTTPS Jarvis Call URL directly to the phone (`share.uri`).
2. Worldwide 4G/5G Incoming Call via Telegram (`@jarvis_rk800_bot`):
   - Sends an instant "Incoming Call from JARVIS" card with a 1-tap
     [📞 رد على جارفس — Answer Live Call] button opening the live HTTPS full-duplex call UI.
   - Sends a native Telegram Voice Note (`sendVoice` OGG/Opus) in Jarvis's voice speaking the
     reason he is calling!
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import wave
from pathlib import Path
from typing import Any

from .. import config as rkconfig
from .. import paths
from . import tts

PHONE_PORT = 18795
PHONE_TOKEN_PATH = paths.CONFIG_DIR / "phone_token"
PHONE_URL_PATH = paths.STATE_DIR / "phone_url.txt"
TG_BRIDGE_DIR = Path.home() / ".config/opencode/telegram-bridge"


def get_or_create_phone_token() -> str:
    """Return persistent secret bearer token protecting the HTTPS Phone Call UI."""
    PHONE_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    if PHONE_TOKEN_PATH.is_file():
        tok = PHONE_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if len(tok) >= 24:
            return tok
    tok = secrets.token_urlsafe(24)
    PHONE_TOKEN_PATH.write_text(tok + "\n", encoding="utf-8")
    try:
        os.chmod(PHONE_TOKEN_PATH, 0o600)
    except OSError:
        pass
    return tok


def get_live_phone_url(*, incoming: bool = False, reason: str = "") -> str:
    """Return the active HTTPS phone call URL (Cloudflare Quick Tunnel or local LAN fallback)."""
    tok = get_or_create_phone_token()
    base = ""
    if PHONE_URL_PATH.is_file():
        try:
            cand = PHONE_URL_PATH.read_text(encoding="utf-8").strip()
            if cand.startswith("https://"):
                base = cand.rstrip("/")
        except OSError:
            pass
    if not base:
        lan_ip = "127.0.0.1"
        try:
            out = subprocess.check_output(["ip", "-4", "route", "get", "1.1.1.1"], text=True, timeout=2.0)
            toks = out.split()
            if "src" in toks:
                lan_ip = toks[toks.index("src") + 1]
        except Exception:
            pass
        base = f"http://{lan_ip}:{PHONE_PORT}"
    params = {"token": tok}
    if incoming:
        params["incoming"] = "1"
    if reason:
        params["reason"] = reason[:180]
    return f"{base}/?{urllib.parse.urlencode(params)}"


def list_gsconnect_devices() -> list[dict[str, Any]]:
    """Query GNOME GSConnect D-Bus for paired phones and their live connection status."""
    gdbus = shutil.which("gdbus")
    if not gdbus:
        return []
    try:
        res = subprocess.run(
            [
                gdbus, "call", "--session",
                "--dest", "org.gnome.Shell.Extensions.GSConnect",
                "--object-path", "/org/gnome/Shell/Extensions/GSConnect",
                "--method", "org.freedesktop.DBus.ObjectManager.GetManagedObjects",
            ],
            capture_output=True, text=True, timeout=3.0,
        )
        if res.returncode != 0:
            return []
        out = res.stdout
        devices: list[dict[str, Any]] = []
        for m in re.finditer(
            r"(/org/gnome/Shell/Extensions/GSConnect/Device/[A-Za-z0-9_]+)':\s*\{([^}]+)\}",
            out,
        ):
            obj_path = m.group(1)
            block = m.group(2)
            name_m = re.search(r"'Name':\s*<'([^']+)'", block)
            conn_m = re.search(r"'Connected':\s*<(true|false)>", block)
            pair_m = re.search(r"'Paired':\s*<(true|false)>", block)
            if name_m:
                devices.append({
                    "path": obj_path,
                    "name": name_m.group(1),
                    "connected": bool(conn_m and conn_m.group(1) == "true"),
                    "paired": bool(pair_m and pair_m.group(1) == "true"),
                })
        return devices
    except Exception:
        return []


def ring_via_gsconnect(call_url: str = "", ring: bool = True) -> list[str]:
    """Ring connected GSConnect phone(s) and push the call URL directly to the phone."""
    gdbus = shutil.which("gdbus")
    if not gdbus:
        return []
    rung: list[str] = []
    for dev in list_gsconnect_devices():
        if not (dev["paired"] and dev["connected"]):
            continue
        ok_any = False
        if ring:
            try:
                r = subprocess.run(
                    [
                        gdbus, "call", "--session",
                        "--dest", "org.gnome.Shell.Extensions.GSConnect",
                        "--object-path", dev["path"],
                        "--method", "org.gtk.Actions.Activate",
                        "ring", "[]", "{}",
                    ],
                    capture_output=True, text=True, timeout=3.0,
                )
                if r.returncode == 0:
                    ok_any = True
            except Exception:
                pass
        if call_url:
            try:
                esc_url = call_url.replace("\\", "\\\\").replace("'", "\\'")
                r = subprocess.run(
                    [
                        gdbus, "call", "--session",
                        "--dest", "org.gnome.Shell.Extensions.GSConnect",
                        "--object-path", dev["path"],
                        "--method", "org.gtk.Actions.Activate",
                        "uri", f"[<'{esc_url}'>]", "{}",
                    ],
                    capture_output=True, text=True, timeout=3.0,
                )
                if r.returncode == 0:
                    ok_any = True
            except Exception:
                pass
        if ok_any:
            rung.append(dev["name"])
    return rung


def synthesize_voice_note_ogg(text: str, out_ogg: Path) -> bool:
    """Synthesize a crisp Telegram OGG/Opus voice note using Jarvis's configured free voice."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not text.strip():
        return False
    cfg, _ = rkconfig.load()
    sp = tts.Speaker(cfg)
    lang = tts.detect_speech_lang(text, fallback="ar")
    pcm = b""
    pref = str(cfg.get("voice", {}).get("tts_provider") or "gemini").lower()
    # Cloud-first voice chain: Google AI Studio Primary -> Fish Secondary -> Retry Google -> Groq -> Edge -> Local LAST
    if pref == "fish":
        order = ["fish", "gemini", "groq", "edge", "voicebox"]
    elif pref == "voicebox":
        order = ["voicebox", "gemini", "fish"]
    else:
        order = ["gemini", "fish", "gemini_retry", "groq", "edge", "voicebox"]
    wav_direct = b""
    tmp_wav = out_ogg.with_suffix(".tmp.wav")
    for prov in order:
        if prov == "gemini" and sp._gemini_ready():
            pcm = sp._gemini_fetch_pcm(text, lang)
        elif prov == "fish" and sp._fish_ready(lang):
            pcm = sp._fish_fetch_pcm(text, lang)
        elif prov == "gemini_retry" and sp._gemini_has_key():
            pcm = sp._gemini_fetch_pcm(text, lang, force_retry=True)
        elif prov == "groq" and sp._groq_ready():
            wav_direct = sp._groq_fetch_wav(text, lang)
            if wav_direct and len(wav_direct) >= 800:
                break
        elif prov == "edge" and sp._edge_ready():
            if sp._edge_synthesize_wav(text, lang, tmp_wav) and tmp_wav.is_file() and tmp_wav.stat().st_size > 400:
                wav_direct = tmp_wav.read_bytes()
                break
        elif prov == "voicebox" and sp._voicebox_ready():
            pcm = sp._voicebox_fetch_pcm(text, lang)
        if pcm and len(pcm) >= 800:
            break

    try:
        if wav_direct and len(wav_direct) >= 800:
            tmp_wav.write_bytes(wav_direct)
        elif pcm and len(pcm) >= 800:
            with wave.open(str(tmp_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(pcm)
        else:
            if not sp.synthesize(text, lang, tmp_wav):
                return False
        res = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error", "-i", str(tmp_wav),
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=8",
                "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip",
                str(out_ogg),
            ],
            capture_output=True, timeout=20,
        )
        return res.returncode == 0 and out_ogg.is_file() and out_ogg.stat().st_size > 400
    except Exception:
        return False
    finally:
        tmp_wav.unlink(missing_ok=True)


def send_telegram_voice(ogg_path: Path, caption: str = "", reply_markup: dict | None = None) -> bool:
    """Upload a native Telegram OGG/Opus voice bubble (`sendVoice`) via SNI-aware bridge."""
    if str(TG_BRIDGE_DIR) not in sys.path:
        sys.path.insert(0, str(TG_BRIDGE_DIR))
    import bridge

    cfg = json.loads((TG_BRIDGE_DIR / "config.json").read_text(encoding="utf-8"))
    token = cfg["bot_token"]
    ids = cfg.get("allowed_chat_ids") or cfg.get("allowed_user_ids") or []
    if not ids:
        return False
    chat_id = ids[0]
    tg = bridge.TG(token)

    boundary = "----JarvisVoice" + secrets.token_hex(8)
    parts: list[bytes] = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode("utf-8"),
    ]
    if caption:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption[:900]}\r\n'.encode("utf-8")
        )
    if reply_markup:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="reply_markup"\r\n\r\n{json.dumps(reply_markup, ensure_ascii=False)}\r\n'.encode("utf-8")
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="voice"; filename="{ogg_path.name}"\r\n'
        f'Content-Type: audio/ogg\r\n\r\n'.encode("utf-8")
        + ogg_path.read_bytes()
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)

    host = "api.telegram.org"
    ips = bridge.resolve_host(host)
    for ip in ips[:3]:
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            conn = bridge._SniConnection(host, 443, timeout=60, context=ctx)
            conn.sni = tg.sni
            conn.ip = ip
            conn.request(
                "POST", f"/bot{token}/sendVoice", body=body,
                headers={"Host": host, "Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
            )
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            res = json.loads(raw)
            if res.get("ok"):
                return True
        except Exception:
            continue
    return False


def push_ring_to_app(
    reason: str,
    *,
    delay_seconds: float = 0.0,
    is_alarm: bool = False,
    at_label: str = "",
) -> dict[str, Any]:
    """Push immediate OR persistent scheduled incoming call directly to the Jarvis RK800 Android App."""
    import urllib.request
    payload = {
        "reason": str(reason or "جارفس يتصل بك الآن").strip()[:300],
        "delay_seconds": max(0.0, float(delay_seconds or 0.0)),
        "is_alarm": bool(is_alarm),
        "at_label": str(at_label or "").strip()[:60],
    }
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{PHONE_PORT}/api/internal/ring",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        pass
    return {"ok": False}


def call_user(
    reason: str = "جارفس يتصل بك الآن",
    *,
    ring_phone: bool = True,
    include_voice: bool = False,
    send_telegram_link: bool = False,
    is_alarm: bool = False,
    at_label: str = "",
) -> dict[str, Any]:
    """Actively call the user's Android App directly (NO Telegram links by default!)."""
    reason_clean = str(reason or "جارفس يتصل بك الآن").strip()[:300]

    # 1. Push real-time native incoming call ring directly to the Jarvis RK800 Android App!
    ring_res = push_ring_to_app(reason_clean, delay_seconds=0.0, is_alarm=is_alarm, at_label=at_label)
    app_rung = bool(ring_res.get("ok"))

    # 2. Optionally ring paired phone on Wi-Fi via GSConnect (no web URL spam)
    rung_devices = ring_via_gsconnect("", ring=ring_phone) if (ring_phone and not app_rung) else []

    tg_ok = False
    voice_ok = False
    call_url = ""
    if send_telegram_link:
        call_url = get_live_phone_url(incoming=True, reason=reason_clean)
        if str(TG_BRIDGE_DIR) not in sys.path:
            sys.path.insert(0, str(TG_BRIDGE_DIR))
        import bridge
        cfg = json.loads((TG_BRIDGE_DIR / "config.json").read_text(encoding="utf-8"))
        tg = bridge.TG(cfg["bot_token"])
        ids = cfg.get("allowed_chat_ids") or cfg.get("allowed_user_ids") or []
        if ids:
            chat_id = ids[0]
            tg_ok = bool(tg.send(chat_id, f"📞 مكالمة واردة على تطبيق جارفيس: {reason_clean}"))

    return {
        "ok": bool(app_rung or rung_devices or tg_ok),
        "app_ring_pushed": app_rung,
        "call": ring_res.get("call"),
        "gsconnect_rung": rung_devices,
        "telegram_sent": tg_ok,
        "telegram_link_sent": False,
        "voice_note_sent": voice_ok,
        "call_url": call_url,
    }


_SCHEDULED_LOCK = threading.Lock()
_SCHEDULED_TIMERS: dict[str, threading.Timer] = {}


def format_delay(seconds: float, *, is_ar: bool = True) -> str:
    sec = max(1, int(round(seconds)))
    if sec < 60:
        if is_ar:
            return "ثانية واحدة" if sec == 1 else (f"{sec} ثوانٍ" if sec <= 10 else f"{sec} ثانية")
        return "1 second" if sec == 1 else f"{sec} seconds"
    hours, rem_h = divmod(sec, 3600)
    mins, rem = divmod(rem_h, 60)
    if hours > 0:
        if is_ar:
            h_txt = "ساعة واحدة" if hours == 1 else ("ساعتين" if hours == 2 else f"{hours} ساعات" if hours <= 10 else f"{hours} ساعة")
            return h_txt if mins == 0 else f"{h_txt} و{mins} دقيقة"
        return f"{hours}h" if mins == 0 else f"{hours}h {mins}m"
    if rem == 0:
        if is_ar:
            if mins == 1:
                return "دقيقة واحدة"
            if mins == 2:
                return "دقيقتين"
            return f"{mins} دقائق" if mins <= 10 else f"{mins} دقيقة"
        return "1 minute" if mins == 1 else f"{mins} minutes"
    if is_ar:
        return f"{mins} دقيقة و{rem} ثانية"
    return f"{mins}m {rem}s"


def schedule_call_user(
    reason: str = "جارفس يتصل بك الآن",
    delay_seconds: float = 0.0,
    *,
    ring_phone: bool = True,
    include_voice: bool = False,
    is_alarm: bool = False,
    at_label: str = "",
) -> dict[str, Any]:
    """Ring the user's Android App immediately OR persist a reliable scheduled alarm/callback in jarvis-phone."""
    delay = max(0.0, min(86400.0, float(delay_seconds or 0.0)))
    reason_clean = str(reason or "جارفس يتصل بك الآن").strip()[:300]
    if delay <= 0.5:
        return call_user(reason_clean, ring_phone=ring_phone, include_voice=False, is_alarm=is_alarm, at_label=at_label)

    # Persist directly inside jarvis-phone.service so alarms survive daemon restarts!
    res = push_ring_to_app(reason_clean, delay_seconds=delay, is_alarm=is_alarm, at_label=at_label)
    if res.get("ok"):
        return {
            "ok": True,
            "scheduled": True,
            "job_id": res.get("job_id") or secrets.token_hex(6),
            "delay_seconds": int(round(delay)),
            "fire_at": res.get("fire_at") or (time.time() + delay),
            "reason": reason_clean,
            "is_alarm": bool(is_alarm),
            "at_label": at_label,
            "persistent": True,
            "telegram_link_sent": False,
        }

    # Local in-process fallback only if jarvis-phone.service was momentarily unreachable
    job_id = secrets.token_hex(6)
    fire_at = time.time() + delay

    def _fire() -> None:
        with _SCHEDULED_LOCK:
            _SCHEDULED_TIMERS.pop(job_id, None)
        try:
            call_user(reason_clean, ring_phone=ring_phone, include_voice=False, is_alarm=is_alarm, at_label=at_label)
        except Exception:
            pass

    t = threading.Timer(delay, _fire)
    t.daemon = True
    t.name = f"jarvis-scheduled-call-{job_id}"
    with _SCHEDULED_LOCK:
        _SCHEDULED_TIMERS[job_id] = t
    t.start()
    return {
        "ok": True,
        "scheduled": True,
        "job_id": job_id,
        "delay_seconds": int(round(delay)),
        "fire_at": fire_at,
        "reason": reason_clean,
    }
