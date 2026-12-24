"""Speech recognition: Free Groq Whisper Large-v3-Turbo primary + local faster-whisper fallback.

- Uses Groq's free `whisper-large-v3-turbo` LPU endpoint (~200-350 ms, 1.55B model)
  for dramatically better Arabic (Levantine/Jordanian/MSA) + English + mixed accuracy.
- Filters out Whisper silence/echo hallucinations ("Thank you.", "MBC", etc.).
- Automatically falls back to local `faster-whisper` (CPU, offline) if Groq is unavailable.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any

import numpy as np

_MODEL_CACHE: dict[tuple, Any] = {}
_LOCK = threading.Lock()
_GROQ_DISABLED_UNTIL = 0.0
_GEMINI_STT_DISABLED_UNTIL = 0.0
_GEMINI_STT_MODEL_COOLDOWN: dict[str, float] = {}

_INITIAL_PROMPT = (
    "جارفيس، يوسف، كيفك، شو أخبارك، شو في، زبط، حسّن، افتح المتصفح، ابحث عن، اتصل فيني، "
    "الصوت، ثمنيل، فيفالدي، أوبن كود، فيش أوديو، لايف فيجن، كليك ماوس، ستريميو، يوتيوب، تيليغرام، شت داون. "
    "Jarvis, Youssef, OpenCode, Antigravity, Vivaldi, Fish Audio, Live Vision, STT, TTS, Stremio, Steam, Obsidian, Telegram, YouTube, Linux, XWayland."
)

# Famous Whisper silence/echo ghost hallucinations (only dropped when low-energy / suspicious)
_GHOST_PHRASES = {
    "thank you", "thanks", "thank you very much", "thanks for watching",
    "thank you for watching", "you", "bye", "mbc", "amara.org",
    "subtitles by", "subscribe", "اشتركوا في القناة", "شكرا للمشاهدة",
    "شكراً للمشاهدة", "ترجمة", "الترجمة", "مع السلامة",
    "شكرا", "شكراً", "شكرا لك", "شكراً لك", "اه", "آه",
}

_LANG_NAME_TO_CODE = {
    "english": "en",
    "arabic": "ar",
    "en": "en",
    "ar": "ar",
    "french": "fr",
    "russian": "ru",
    "italian": "it",
    "urdu": "ur",
    "persian": "fa",
    "hindi": "hi",
    "welsh": "cy",
    "spanish": "es",
    "german": "de",
}


class STTError(RuntimeError):
    pass


def _free_llm_key(provider_id: str, env_names: tuple[str, ...]) -> str:
    for name in env_names:
        val = (os.environ.get(name) or "").strip()
        if val:
            return val
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        home = Path.home() / ".free-llm"
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        keys = ((cfg.get("providers") or {}).get(provider_id) or {}).get("keys") or []
        if not keys:
            return ""
        raw_val = str(keys[0].get("value") or "")
        if not raw_val.startswith("enc:v1:"):
            return raw_val
        master = base64.b64decode((home / "master.key").read_text(encoding="utf-8").strip())
        _, _, iv_b, tag_b, ct_b = raw_val.split(":")
        return AESGCM(master).decrypt(
            base64.b64decode(iv_b),
            base64.b64decode(ct_b) + base64.b64decode(tag_b),
            None,
        ).decode("utf-8")
    except Exception:
        return ""


def _groq_key() -> str:
    return _free_llm_key("groq-cloud", ("GROQ_API_KEY",))


def _gemini_key() -> str:
    return _free_llm_key("google-ai-studio", ("GEMINI_API_KEY", "GOOGLE_API_KEY"))


def _condition_audio(audio_f32: np.ndarray) -> np.ndarray:
    """Remove DC offset and gently normalize quiet speech to -1.5 dBFS (capped gain so silence stays silent)."""
    if audio_f32.size == 0:
        return audio_f32
    sig = audio_f32.astype(np.float32)
    sig = sig - float(np.mean(sig))
    peak = float(np.max(np.abs(sig)))
    if peak > 0.015:
        gain = min(8.0, 0.85 / peak)
        if gain > 1.05:
            sig = np.clip(sig * gain, -1.0, 1.0)
    return sig


def _transcribe_gemini(audio_f32: np.ndarray, *, language: str | None = None) -> dict | None:
    """Google Gemini 3.x Flash native audio transcription (exceptional Jordanian/Levantine Arabic + English)."""
    global _GEMINI_STT_DISABLED_UNTIL
    now = time.monotonic()
    if now < _GEMINI_STT_DISABLED_UNTIL:
        return None
    key = _gemini_key()
    if not key:
        return None

    wav_b64 = base64.b64encode(_audio_to_wav_bytes(audio_f32)).decode("ascii")
    lang_hint = f" Focus on language: {language}." if language else ""
    prompt = (
        "Transcribe this user voice recording verbatim in the exact spoken language(s) "
        "(Jordanian/Levantine/MSA Arabic and/or English, preserving natural Arabic+English code-switching). "
        "Output ONLY the exact words spoken — no quotes, no commentary, no translation. "
        "If there is only silence or noise with no intelligible speech, output an empty string."
        + lang_hint
    )
    payload = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": "audio/wav", "data": wav_b64}},
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 512},
    }).encode("utf-8")

    t0 = time.monotonic()
    models = (
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3-flash-preview",
    )
    for model in models:
        if time.monotonic() < _GEMINI_STT_MODEL_COOLDOWN.get(model, 0.0):
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            txt = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip().strip('"').strip("'")
            if _is_hallucination(txt, audio_f32):
                txt = ""
            lang = "ar" if re.search(r"[\u0600-\u06FF]", txt) else (language or "en")
            return {
                "text": txt,
                "lang": lang,
                "prob": 0.95 if txt else 0.0,
                "seconds": round(time.monotonic() - t0, 2),
                "audio_seconds": round(float(audio_f32.size) / 16000.0, 2),
                "provider": f"gemini:{model}",
            }
        except urllib.error.HTTPError as err:
            if err.code == 429:
                _GEMINI_STT_MODEL_COOLDOWN[model] = time.monotonic() + 180.0
                continue
            if err.code in (404, 500, 502, 503, 504):
                _GEMINI_STT_MODEL_COOLDOWN[model] = time.monotonic() + (600.0 if err.code == 404 else 45.0)
                continue
            _GEMINI_STT_DISABLED_UNTIL = time.monotonic() + 45.0
            return None
        except Exception:
            _GEMINI_STT_MODEL_COOLDOWN[model] = time.monotonic() + 30.0
            continue
    _GEMINI_STT_DISABLED_UNTIL = time.monotonic() + 60.0
    return None


def _audio_to_wav_bytes(audio_f32: np.ndarray, sample_rate: int = 16000) -> bytes:
    clipped = np.clip(audio_f32, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _is_hallucination(text: str, audio_f32: np.ndarray, *, no_speech_prob: float = 0.0, avg_logprob: float = 0.0) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    norm = re.sub(r"[\s.!?,؟،]+", " ", t.lower()).strip()
    if not norm:
        return True
    rms = float(np.sqrt(np.mean(audio_f32.astype(np.float32) ** 2))) if audio_f32.size else 0.0
    # Drop obvious silence/noise hallucinations
    if no_speech_prob > 0.72 and rms < 0.03:
        return True
    if avg_logprob < -1.25 and len(norm) < 25:
        return True
    if norm in _GHOST_PHRASES and (rms < 0.035 or no_speech_prob > 0.35 or audio_f32.size < 16000 * 1.4):
        return True
    # Drop repetitive single-char / garbage loops like "AAAAAA" or "........."
    if len(set(norm.replace(" ", ""))) <= 1 and len(norm) >= 3:
        return True
    return False


def _groq_transcribe_once(
    wav_bytes: bytes,
    key: str,
    *,
    model: str = "whisper-large-v3-turbo",
    language: str | None = None,
    timeout: float = 10.0,
) -> dict:
    boundary = "----JarvisGroqSTT" + secrets.token_hex(8)
    parts: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    _add_field("model", model)
    _add_field("response_format", "verbose_json")
    _add_field("temperature", "0.0")
    _add_field("prompt", _INITIAL_PROMPT)
    if language:
        _add_field("language", language)

    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
        + wav_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)

    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "JarvisRK800/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _transcribe_groq(
    audio_f32: np.ndarray,
    *,
    model: str = "whisper-large-v3-turbo",
    language: str | None = None,
    allowed_languages: list[str] | None = None,
) -> dict | None:
    global _GROQ_DISABLED_UNTIL
    if time.monotonic() < _GROQ_DISABLED_UNTIL:
        return None
    key = _groq_key()
    if not key:
        return None

    wav_bytes = _audio_to_wav_bytes(audio_f32)
    t0 = time.monotonic()
    try:
        data = _groq_transcribe_once(wav_bytes, key, model=model, language=language)
    except urllib.error.HTTPError as err:
        _GROQ_DISABLED_UNTIL = time.monotonic() + (90.0 if err.code == 429 else 45.0)
        return None
    except Exception:
        _GROQ_DISABLED_UNTIL = time.monotonic() + 30.0
        return None

    text = str(data.get("text") or "").strip()
    raw_lang = str(data.get("language") or language or "en").strip().lower()
    lang = _LANG_NAME_TO_CODE.get(raw_lang, raw_lang[:2] or "en")
    segs = data.get("segments") or []
    no_speech = max((float(s.get("no_speech_prob") or 0.0) for s in segs), default=0.0)
    avg_lp = min((float(s.get("avg_logprob") or 0.0) for s in segs), default=0.0)

    # If Groq guessed a language outside [en, ar] (e.g. Urdu/Welsh/French for Arabic),
    # retry once forcing Arabic so Levantine/Jordanian phrases always come back in clean Arabic!
    allowed = [str(x).lower() for x in (allowed_languages or ["en", "ar"])]
    if language is None and allowed and lang not in allowed:
        fallback = "ar" if "ar" in allowed else allowed[0]
        try:
            data2 = _groq_transcribe_once(wav_bytes, key, model=model, language=fallback)
            text2 = str(data2.get("text") or "").strip()
            if text2:
                text = text2
                lang = fallback
                segs2 = data2.get("segments") or []
                no_speech = max((float(s.get("no_speech_prob") or 0.0) for s in segs2), default=0.0)
                avg_lp = min((float(s.get("avg_logprob") or 0.0) for s in segs2), default=0.0)
        except Exception:
            pass

    if _is_hallucination(text, audio_f32, no_speech_prob=no_speech, avg_logprob=avg_lp):
        text = ""

    return {
        "text": text,
        "lang": lang,
        "prob": round(max(0.0, 1.0 - no_speech), 3),
        "seconds": round(time.monotonic() - t0, 2),
        "audio_seconds": round(float(audio_f32.size) / 16000.0, 2),
        "provider": f"groq:{model}",
    }


def _load(model_name: str, threads: int, compute: str):
    key = (model_name, threads, compute)
    with _LOCK:
        if key in _MODEL_CACHE:
            return _MODEL_CACHE[key]
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:  # pragma: no cover
            raise STTError(f"faster-whisper not installed: {exc}") from exc
        model = WhisperModel(
            model_name,
            device="cpu",
            compute_type=compute,
            cpu_threads=max(1, threads),
            num_workers=1,
        )
        _MODEL_CACHE[key] = model
        return model


def _decode(model, audio_f32: np.ndarray, *, language: str | None, beam_size: int):
    segments, info = model.transcribe(
        audio_f32,
        language=language,
        beam_size=beam_size,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
        condition_on_previous_text=False,
        without_timestamps=True,
        initial_prompt=_INITIAL_PROMPT,
    )
    seg_list = list(segments)
    text = " ".join(seg.text.strip() for seg in seg_list).strip()
    no_speech = max((float(getattr(seg, "no_speech_prob", 0.0) or 0.0) for seg in seg_list), default=0.0)
    avg_lp = min((float(getattr(seg, "avg_logprob", 0.0) or 0.0) for seg in seg_list), default=0.0)
    lang = getattr(info, "language", language or "en") or "en"
    prob = float(getattr(info, "language_probability", 0.0) or 0.0)
    return text, lang, prob, no_speech, avg_lp


def transcribe(
    audio: np.ndarray,
    *,
    model_name: str = "small",
    threads: int = 6,
    compute: str = "int8",
    language: str | None = None,
    allowed_languages: list[str] | None = None,
    beam_size: int = 2,
    provider: str = "groq",
    groq_model: str = "whisper-large-v3",
) -> dict:
    """Transcribe float32 mono 16 kHz audio.

    Priority:
      1. Free Groq Whisper Large-v3 (full accuracy LPU — Arabic + English + code-switching)
      2. Free Google Gemini 2.5 Flash Native Audio STT (automatic rescue if Groq fails or low confidence!)
      3. Local offline faster-whisper fallback
    """
    if audio is None or audio.size == 0:
        return {"text": "", "lang": language or "en", "prob": 0.0, "seconds": 0.0, "provider": "none"}
    raw_f32 = audio.astype(np.float32)

    # 0-ms pre-API silence gate BEFORE normalization: never send quiet ambient hum to STT
    rms_val = float(np.sqrt(np.mean(raw_f32 ** 2)))
    peak_val = float(np.max(np.abs(raw_f32)))
    if rms_val < 0.0055 and peak_val < 0.025:
        return {"text": "", "lang": language or "en", "prob": 0.0, "seconds": 0.0, "audio_seconds": round(float(audio.size) / 16000, 2), "provider": "silence-gate"}

    # Clean DC offset + gentle peak normalization so quiet / distant speech is crystal clear!
    audio_f32 = _condition_audio(raw_f32)

    prov = str(provider or "groq").lower()

    # Priority 1: Free Groq Whisper Large-v3 (full unpruned 1.55B model — best Arabic/English!)
    if prov in ("groq", "auto"):
        res = _transcribe_groq(
            audio_f32,
            model=groq_model or "whisper-large-v3",
            language=language,
            allowed_languages=allowed_languages,
        )
        if res is not None:
            # If Groq was uncertain or returned a tiny fragment on longer speech, cross-check with Gemini Native Audio!
            audio_sec = float(res.get("audio_seconds") or 0.0)
            txt_clean = str(res.get("text") or "").strip()
            weak_fragment = (audio_sec >= 1.2 and len(txt_clean) <= 5)
            if (not txt_clean or res.get("prob", 1.0) < 0.70 or weak_fragment) and peak_val >= 0.04:
                gem = _transcribe_gemini(audio_f32, language=language)
                if gem and gem.get("text") and (not txt_clean or len(gem["text"]) > len(txt_clean)):
                    return gem
            return res

    # Priority 2: Free Google Gemini 2.5 Flash Native Audio STT
    if prov in ("gemini", "groq", "auto"):
        gem = _transcribe_gemini(audio_f32, language=language)
        if gem is not None:
            return gem

    # Priority 3: Local offline faster-whisper fallback
    model = _load(model_name, threads, compute)
    t0 = time.monotonic()
    text, lang, prob, no_speech, avg_lp = _decode(model, audio_f32, language=language, beam_size=beam_size)

    allowed = [str(x).lower() for x in (allowed_languages or ["en", "ar"])]
    if language is None and allowed and lang.lower() not in allowed:
        fallback = "ar" if "ar" in allowed else allowed[0]
        text2, lang2, prob2, ns2, lp2 = _decode(model, audio_f32, language=fallback, beam_size=beam_size)
        if text2:
            text, lang, prob, no_speech, avg_lp = text2, lang2, prob2, ns2, lp2

    if _is_hallucination(text, audio_f32, no_speech_prob=no_speech, avg_logprob=avg_lp):
        text = ""

    elapsed = time.monotonic() - t0
    return {
        "text": text,
        "lang": lang,
        "prob": round(prob, 3),
        "seconds": round(elapsed, 2),
        "audio_seconds": round(float(audio.size) / 16000, 2),
        "provider": f"local:{model_name}",
    }


def available(model_name: str = "small") -> tuple[bool, str]:
    if _groq_key():
        return True, "Groq Whisper Large-v3-Turbo (free) + local faster-whisper ready"
    try:
        _load(model_name, 2, "int8")
        return True, f"faster-whisper '{model_name}' ready"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def warm(model_name: str = "small", threads: int = 6, compute: str = "int8") -> None:
    # Keep local model warm for instant offline fallback
    _load(model_name, threads, compute)
