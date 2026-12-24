"""Text-to-speech: Free Edge Neural TTS primary, Fish Audio optional, Piper offline fallback.

Supports sentence chunking, live RMS envelope for orb animation, volume control,
instant barge-in cancellation, provider cooldowns, and acknowledgement caching.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path
from typing import Callable

from .. import paths

PIPER = str(paths.PROJECT_DIR / ".venv" / "bin" / "piper")

# Curated high-quality neural voices for Microsoft Edge TTS (completely free, no API key)
EDGE_VOICES_EN = [
    ("en-GB-RyanNeural", "Ryan (British Male — Jarvis)"),
    ("en-GB-ThomasNeural", "Thomas (British Male — Calm)"),
    ("en-GB-OllieMultilingualNeural", "Ollie (British Male — Multilingual)"),
    ("en-US-AndrewNeural", "Andrew (US Male — Warm)"),
    ("en-US-AndrewMultilingualNeural", "Andrew (US Male — Multilingual)"),
    ("en-US-BrianNeural", "Brian (US Male — Deep)"),
    ("en-US-BrianMultilingualNeural", "Brian (US Male — Multilingual)"),
    ("en-US-GuyNeural", "Guy (US Male — Crisp)"),
    ("en-US-ChristopherNeural", "Christopher (US Male — Authoritative)"),
    ("en-US-EricNeural", "Eric (US Male — Clear)"),
    ("en-US-RogerNeural", "Roger (US Male — Mature)"),
    ("en-US-SteffanNeural", "Steffan (US Male — Smooth)"),
    ("en-AU-WilliamNeural", "William (Australian Male)"),
    ("en-CA-LiamNeural", "Liam (Canadian Male)"),
    ("en-IE-ConnorNeural", "Connor (Irish Male)"),
    ("en-GB-SoniaNeural", "Sonia (British Female)"),
    ("en-GB-LibbyNeural", "Libby (British Female — Bright)"),
    ("en-US-AvaNeural", "Ava (US Female — Natural)"),
    ("en-US-EmmaNeural", "Emma (US Female — Warm)"),
    ("en-US-JennyNeural", "Jenny (US Female — Friendly)"),
]

EDGE_VOICES_AR = [
    ("ar-JO-TaimNeural", "Taim (Jordanian Arabic Male)"),
    ("ar-SA-HamedNeural", "Hamed (Saudi Arabic Male)"),
    ("ar-AE-HamdanNeural", "Hamdan (UAE Arabic Male)"),
    ("ar-EG-ShakirNeural", "Shakir (Egyptian Arabic Male)"),
    ("ar-LB-RamiNeural", "Rami (Lebanese Arabic Male)"),
    ("ar-SY-LaithNeural", "Laith (Syrian Arabic Male)"),
    ("ar-IQ-BasselNeural", "Bassel (Iraqi Arabic Male)"),
    ("ar-QA-MoazNeural", "Moaz (Qatari Arabic Male)"),
    ("ar-KW-FahedNeural", "Fahed (Kuwaiti Arabic Male)"),
    ("ar-OM-AbdullahNeural", "Abdullah (Omani Arabic Male)"),
    ("ar-BH-AliNeural", "Ali (Bahraini Arabic Male)"),
    ("ar-MA-JamalNeural", "Jamal (Moroccan Arabic Male)"),
    ("ar-DZ-IsmaelNeural", "Ismael (Algerian Arabic Male)"),
    ("ar-TN-HediNeural", "Hedi (Tunisian Arabic Male)"),
    ("ar-YE-SalehNeural", "Saleh (Yemeni Arabic Male)"),
    ("ar-JO-SanaNeural", "Sana (Jordanian Arabic Female)"),
    ("ar-SA-ZariyahNeural", "Zariyah (Saudi Arabic Female)"),
    ("ar-AE-FatimaNeural", "Fatima (UAE Arabic Female)"),
    ("ar-EG-SalmaNeural", "Salma (Egyptian Arabic Female)"),
    ("ar-LB-LaylaNeural", "Layla (Lebanese Arabic Female)"),
]

FISH_VOICES_EN = [
    ("14129c3e320149449d6bada6862f7338", "Jarvis Deep (MCU Measured)"),
    ("612b878b113047d9a770c069c8b4fdfe", "Jarvis (MCU Classic)"),
    ("b841fc010afe43efa1b9fb702832988d", "JARVIS 1 (Paul Bettany)"),
    ("f22f684f44d74c4a86d72d95c296ba26", "Jarvis Iron Man (Deep)"),
]

FISH_VOICES_AR = [
    ("b26519ebdcd14bec967c020c5aabc927", "Youssef Clear AR (يوسف)"),
    ("a557917680b9417688a802bcaf3d1730", "Robin Clear Assistant AR (روبين واضح وطبيعي)"),
    ("c3e5d81d807f4cbc9a0c2872a4dea9ea", "Clear Arabic Assistant (صوت راوي عربي واضح)"),
    ("27c3d5e27b664b1cb692699a661ed91a", "Ahmed Fakhori (أحمد فاخوري)"),
    ("a381d0da904d402d82d457788d1b90fe", "Omar Clear AR (عمر واضح)"),
    ("6371a2313eff4c1780b9776a8c7d9040", "Deep Jarvis AR (وثائقي عميق)"),
    ("4b06a9b39328408f95420f1ff675cd6d", "NatGeo Deep AR (ناسيونال جيوغرافيك)"),
    ("14129c3e320149449d6bada6862f7338", "Jarvis MCU Cross-Lingual (إنجليزي يتكلم عربي)"),
]

# Natural, crisp pre-cached ready-to-play voice clips (EN + AR, zero "sir" spam)
ACKS: dict[str, dict[str, list[str]]] = {
    "en": {
        "yes": [
            "Yes?",
            "Yeah?",
            "Listening.",
            "Go ahead.",
            "I'm here.",
            "Ready.",
            "What's up?",
            "Hey.",
            "Go on.",
            "All ears.",
            "I'm listening.",
            "Sure, go ahead.",
        ],
        "onit": [
            "On it.",
            "One moment.",
            "Checking now.",
            "Working on it.",
            "Just a second.",
            "Let me check.",
            "Looking into it.",
            "Got it.",
        ],
        "done": [
            "Done.",
            "All set.",
            "Finished.",
            "Complete.",
            "Taken care of.",
            "All sorted.",
        ],
        "opened": [
            "Opened.",
            "It's open.",
            "Launching now.",
            "Opening it now.",
        ],
        "sorry": [
            "Sorry, that failed.",
            "That didn't work.",
            "I couldn't do that.",
            "Something went wrong.",
        ],
        "greeting": [
            "Good morning.",
            "Good afternoon.",
            "Good evening.",
            "You're welcome.",
            "Anytime.",
            "No problem.",
        ],
        "cutting_in": [
            "Got it, jumping in.",
            "Say no more, on it.",
            "Hold on, I've got that.",
        ],
        "browsing": [
            "Opening Vivaldi right in front of you.",
            "Pulling that up in Vivaldi now.",
            "Let me show you on Vivaldi.",
        ],
    },
    "ar": {
        "yes": [
            "نعم؟",
            "أسمعك.",
            "تفضل.",
            "أمرك.",
            "أنا هنا.",
            "جاهز.",
            "هلا.",
            "حاضر.",
            "تفضل، أسمعك.",
            "معك.",
        ],
        "onit": [
            "لحظة واحدة.",
            "جارٍ التنفيذ.",
            "حاضر.",
            "ثانية واحدة.",
            "دعني أتحقق.",
            "جاري الفحص.",
        ],
        "done": [
            "تم.",
            "انتهيت.",
            "جاهز.",
            "كل شيء جاهز.",
            "تم التنفيذ.",
        ],
        "opened": [
            "تم الفتح.",
            "فتحته لك.",
            "جاري التشغيل.",
            "أصبح مفتوحاً.",
        ],
        "sorry": [
            "عذراً، فشل ذلك.",
            "لم أتمكن من ذلك.",
            "حدث خطأ.",
            "تعذر تنفيذ الطلب.",
        ],
        "greeting": [
            "صباح الخير.",
            "مساء الخير.",
            "العفو.",
            "أهلاً بك.",
            "ولا يهمك.",
        ],
        "cutting_in": [
            "حاضر، فهمت عليك.",
            "ثانية، على طول.",
            "تمام، خليني أبدأ فوراً.",
        ],
        "browsing": [
            "حاضر، عم أفتح المتصفح قدامك الآن.",
            "ثانية، أفتحها لك قدامك على المتصفح.",
            "تمام، خليني أوريك على فيفالدي.",
        ],
    },
}

_SENT_SPLIT = re.compile(r"(?<=[.!?؟])\s+|\n+")
_FENCE_STRIP = re.compile(r"```.*?```", re.S)
_MD_STRIP = re.compile(r"[*_`#>\[\]()]")
_AR_CHARS = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHARS = re.compile(r"[A-Za-z]")


def detect_speech_lang(text: str, fallback: str = "en") -> str:
    """Detect actual script language of a sentence so Arabic never goes to an English voice."""
    ar_n = len(_AR_CHARS.findall(text))
    lat_n = len(_LATIN_CHARS.findall(text))
    if ar_n >= 2 and ar_n >= lat_n // 2:
        return "ar"
    if lat_n >= 2 and ar_n == 0:
        return "en"
    return "ar" if ar_n > 0 else (fallback if fallback in ("en", "ar") else "en")


def clean_for_speech(text: str) -> str:
    t = _FENCE_STRIP.sub(" ", str(text or ""))
    t = re.sub(r"https?://\S+", "a link", t)
    t = _MD_STRIP.sub(" ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def split_sentences(text: str, max_len: int = 220) -> list[str]:
    text = clean_for_speech(text)
    if not text:
        return []
    parts = [p.strip() for p in _SENT_SPLIT.split(text) if p.strip()]
    out: list[str] = []
    for p in parts:
        while len(p) > max_len:
            cut = p.rfind(" ", 0, max_len)
            cut = cut if cut > 40 else max_len
            out.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            out.append(p)
    return out


def _pcm_rms(raw: bytes) -> float:
    """Compute perceptual 0..1 RMS level from a s16le PCM chunk."""
    if len(raw) < 4:
        return 0.0
    import numpy as np

    samples = np.frombuffer(raw[: len(raw) - (len(raw) % 2)], dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(samples ** 2)))
    if rms <= 1.0:
        return 0.0
    return max(0.0, min(1.0, (math.log10(rms + 1.0) - 1.5) / 2.6))


def wav_envelope(path: Path, frames_per_sec: int = 25) -> list[float]:
    """Normalised RMS envelope, one value per 1/frames_per_sec seconds."""
    try:
        with wave.open(str(path), "rb") as w:
            rate = w.getframerate()
            nch = w.getnchannels()
            width = w.getsampwidth()
            raw = w.readframes(w.getnframes())
    except (wave.Error, OSError):
        return []
    if width != 2:
        return []
    import numpy as np

    data = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if nch > 1:
        data = data.reshape(-1, nch).mean(axis=1)
    step = max(1, int(rate / frames_per_sec))
    env: list[float] = []
    peak = max(1.0, float(np.max(np.abs(data))) if data.size else 1.0)
    for i in range(0, len(data), step):
        chunk = data[i:i + step]
        if chunk.size == 0:
            continue
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        env.append(min(1.0, (rms / peak) ** 0.6))
    return env


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=0.12)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                proc.kill()
            except OSError:
                pass


class Speaker:
    def __init__(self, cfg: dict, on_rms: Callable[[float], None] | None = None):
        self.cfg = cfg
        self.on_rms = on_rms
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._player: subprocess.Popen | None = None
        self._decoder: subprocess.Popen | None = None
        self._fish_proc: subprocess.Popen | None = None
        self._edge_disabled_until = 0.0
        self._fish_disabled_until = 0.0
        self._groq_disabled_until = 0.0
        self._gemini_disabled_until = 0.0
        self._gemini_model_cooldown: dict[str, float] = {}
        self._voicebox_disabled_until = 0.0
        self._last_provider = "voicebox"
        self._last_error: str | None = None
        self._tmpdir = Path(tempfile.mkdtemp(prefix="rk800-tts-"))
        self._cache_dir = paths.ACK_DIR / "cache"
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._ack_cursor: dict[tuple[str, str], int] = {}
        paths.ACK_DIR.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # status & configuration
    # ------------------------------------------------------------------
    @property
    def is_speaking(self) -> bool:
        """True while audio playback is actively streaming to speakers."""
        return any(
            p is not None and p.poll() is None
            for p in (self._player, self._fish_proc, self._decoder)
        )

    def _vcfg(self) -> dict:
        return self.cfg.get("voice") or {}

    def _volume(self) -> float:
        try:
            return max(0.0, min(1.5, float(self._vcfg().get("volume", 1.0))))
        except (TypeError, ValueError):
            return 1.0

    def voice_for(self, lang: str) -> str:
        v = self._vcfg()
        if lang == "ar":
            return str(v.get("voice_ar") or v.get("voice_en") or "")
        return str(v.get("voice_en") or "")

    def available(self, lang: str) -> bool:
        """True if Piper local voice is available on disk."""
        voice = self.voice_for(lang)
        return bool(voice) and Path(voice).is_file() and Path(PIPER).is_file()

    def status(self) -> dict:
        v = self._vcfg()
        now = time.monotonic()
        return {
            "provider": str(v.get("tts_provider") or "gemini"),
            "last_provider": self._last_provider,
            "speak": bool(v.get("speak", True)),
            "arabic_tts_enabled": bool(v.get("arabic_tts_enabled", True)),
            "gemini_voice": str(v.get("gemini_voice") or "Fenrir"),
            "gemini_configured": bool(self._free_llm_key("google-ai-studio", ("GEMINI_API_KEY", "GOOGLE_API_KEY"))),
            "groq_configured": bool(self._free_llm_key("groq-cloud", ("GROQ_API_KEY",))),
            "edge_voice_en": str(v.get("edge_voice_en") or "en-GB-RyanNeural"),
            "edge_voice_ar": str(v.get("edge_voice_ar") or "ar-JO-TaimNeural"),
            "edge_cooling_down": now < self._edge_disabled_until,
            "fish_configured": bool(self._fish_api_key()),
            "piper_en_ready": self.available("en"),
            "piper_ar_ready": self.available("ar"),
            "error": self._last_error,
        }

    # ------------------------------------------------------------------
    # Edge Neural TTS (Free online primary — zero API key)
    # ------------------------------------------------------------------
    def _edge_cfg(self) -> dict:
        v = self._vcfg()
        return {
            "voice_en": str(v.get("edge_voice_en") or "en-GB-RyanNeural"),
            "voice_ar": str(v.get("edge_voice_ar") or "ar-JO-TaimNeural"),
            "rate": str(v.get("edge_rate") or "+10%"),
            "timeout": float(v.get("edge_timeout") or 8.0),
            "cooldown": float(v.get("edge_cooldown") or 60.0),
        }

    def _edge_ready(self) -> bool:
        if time.monotonic() < self._edge_disabled_until:
            return False
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            return False
        return bool(shutil.which("pw-cat") or shutil.which("pw-play") or shutil.which("ffplay") or shutil.which("mpg123"))

    def _edge_speak(self, text: str, lang: str) -> bool:
        """Real-time streaming Edge Neural TTS -> live ffmpeg -> PipeWire (~250ms TTFA!)."""
        cfg = self._edge_cfg()
        primary_voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
        backup_voice = "ar-SA-HamedNeural" if (lang == "ar" and primary_voice != "ar-SA-HamedNeural") else (
            "ar-JO-TaimNeural" if lang == "ar" else (
                "en-GB-ThomasNeural" if primary_voice != "en-GB-ThomasNeural" else "en-US-AndrewNeural"
            )
        )
        rate = cfg["rate"]
        timeout = cfg["timeout"]
        vol = self._volume()

        ffmpeg = shutil.which("ffmpeg")
        pw_cat = shutil.which("pw-cat")

        # Fast path: true real-time chunk-by-chunk audio streaming (plays on first packet!)
        if ffmpeg and pw_cat:
            last_exc: Exception | None = None
            for voice in (primary_voice, backup_voice):
                if self._stop.is_set():
                    return False
                try:
                    ok = self._edge_stream_live(text, voice, rate, timeout, ffmpeg, pw_cat, vol)
                    if ok:
                        self._last_provider = "edge-stream"
                        self._last_error = None
                        return True
                except Exception as exc:
                    last_exc = exc
                    continue
            if last_exc is not None:
                self._last_error = f"edge_tts: {type(last_exc).__name__}: {last_exc}"
            else:
                self._last_error = "edge_tts: empty audio"
            self._edge_disabled_until = time.monotonic() + cfg["cooldown"]
            return False

        # Fallback buffered path (if ffmpeg or pw-cat missing)
        mp3_bytes = b""
        last_exc = None
        for voice in (primary_voice, backup_voice):
            if self._stop.is_set():
                return False
            try:
                mp3_bytes = self._edge_fetch_mp3(text, voice, rate, timeout)
                if mp3_bytes:
                    break
            except Exception as exc:
                last_exc = exc
                continue

        if not mp3_bytes:
            if last_exc is not None:
                self._last_error = f"edge_tts: {type(last_exc).__name__}: {last_exc}"
            else:
                self._last_error = "edge_tts: empty audio"
            self._edge_disabled_until = time.monotonic() + cfg["cooldown"]
            return False

        if self._stop.is_set():
            return False

        ok = self._play_mp3_bytes(mp3_bytes, volume=vol)
        if ok:
            self._last_provider = "edge"
            self._last_error = None
        return ok

    def _edge_stream_live(
        self, text: str, voice: str, rate: str, timeout: float,
        ffmpeg: str, pw_cat: str, volume: float,
    ) -> bool:
        """Pipe incoming Edge TTS MP3 chunks directly into ffmpeg -> pw-cat for instant playback."""
        import edge_tts

        pcm_rate = 24000
        ff_cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-fflags", "+nobuffer", "-flags", "low_delay",
            "-f", "mp3", "-i", "pipe:0",
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ac", "1", "-ar", str(pcm_rate),
        ]
        if abs(volume - 1.0) > 0.02:
            ff_cmd += ["-af", f"volume={volume:.2f}"]
        ff_cmd.append("pipe:1")

        pw_cmd = [
            pw_cat, "--playback", "--raw",
            "--rate", str(pcm_rate), "--channels", "1", "--format", "s16",
            "--latency", "30ms", "-",
        ]

        dec = subprocess.Popen(
            ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
        )
        player = subprocess.Popen(
            pw_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
        )
        self._decoder = dec
        self._player = player
        assert dec.stdin is not None and dec.stdout is not None and player.stdin is not None

        pcm_bytes_played = [0]

        def _pump_pcm() -> None:
            chunk_size = 1920  # 40 ms @ 24 kHz s16le mono
            try:
                while not self._stop.is_set():
                    chunk = dec.stdout.read(chunk_size)
                    if not chunk:
                        break
                    pcm_bytes_played[0] += len(chunk)
                    try:
                        player.stdin.write(chunk)
                    except (BrokenPipeError, OSError):
                        break
                    if self.on_rms:
                        try:
                            self.on_rms(_pcm_rms(chunk))
                        except Exception:
                            pass
            finally:
                try:
                    player.stdin.close()
                except Exception:
                    pass

        pump_t = threading.Thread(target=_pump_pcm, daemon=True, name="tts-live-pump")
        pump_t.start()

        got_audio = [False]

        async def _stream_edge() -> None:
            comm = edge_tts.Communicate(text, voice=voice, rate=rate)
            async for chunk in comm.stream():
                if self._stop.is_set():
                    break
                if chunk.get("type") == "audio":
                    data = chunk.get("data") or b""
                    if data:
                        got_audio[0] = True
                        try:
                            dec.stdin.write(data)
                            dec.stdin.flush()
                        except (BrokenPipeError, OSError):
                            break

        try:
            asyncio.run(asyncio.wait_for(_stream_edge(), timeout=max(timeout, 25.0)))
            try:
                dec.stdin.close()
            except Exception:
                pass
            pump_t.join(timeout=30.0)
            dec.wait(timeout=5.0)
            player.wait(timeout=15.0)
            return got_audio[0] and pcm_bytes_played[0] > 0 and not self._stop.is_set()
        except Exception:
            _kill_proc(dec)
            _kill_proc(player)
            raise
        finally:
            self._decoder = None
            self._player = None
            if self.on_rms:
                try:
                    self.on_rms(0.0)
                except Exception:
                    pass

    def _edge_fetch_mp3(self, text: str, voice: str, rate: str, timeout: float) -> bytes:
        import edge_tts

        async def _collect() -> bytes:
            comm = edge_tts.Communicate(text, voice=voice, rate=rate)
            buf = bytearray()
            async for chunk in comm.stream():
                if self._stop.is_set():
                    return b""
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        return asyncio.run(asyncio.wait_for(_collect(), timeout=timeout))

    def _play_mp3_bytes(self, mp3_bytes: bytes, *, volume: float = 1.0) -> bool:
        """Decode MP3 bytes to 24 kHz mono s16 PCM and play via PipeWire with live RMS."""
        ffmpeg = shutil.which("ffmpeg")
        pw_cat = shutil.which("pw-cat")
        if ffmpeg and pw_cat:
            return self._play_mp3_via_ffmpeg_pw(mp3_bytes, ffmpeg, pw_cat, volume)

        # Fallback player: write temp mp3 and play with mpg123 or ffplay
        tmp = self._tmpdir / f"edge-{int(time.time() * 1000)}.mp3"
        try:
            tmp.write_bytes(mp3_bytes)
            mpg123 = shutil.which("mpg123")
            ffplay = shutil.which("ffplay")
            if mpg123:
                argv = [mpg123, "-q", str(tmp)]
            elif ffplay:
                argv = [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", str(tmp)]
            else:
                return False
            self._player = subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            rc = self._player.wait()
            return rc == 0 and not self._stop.is_set()
        except OSError:
            return False
        finally:
            self._player = None
            tmp.unlink(missing_ok=True)

    def _play_mp3_via_ffmpeg_pw(self, mp3_bytes: bytes, ffmpeg: str, pw_cat: str, volume: float) -> bool:
        pcm_rate = 24000
        ff_cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ac", "1", "-ar", str(pcm_rate),
        ]
        if abs(volume - 1.0) > 0.02:
            ff_cmd += ["-af", f"volume={volume:.2f}"]
        ff_cmd.append("pipe:1")

        pw_cmd = [
            pw_cat, "--playback", "--raw",
            "--rate", str(pcm_rate), "--channels", "1", "--format", "s16", "-",
        ]
        try:
            dec = subprocess.Popen(
                ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self._decoder = dec
            assert dec.stdin is not None and dec.stdout is not None
            pcm_data, _ = dec.communicate(input=mp3_bytes, timeout=15)
            self._decoder = None
            if dec.returncode != 0 or not pcm_data or self._stop.is_set():
                return False

            player = subprocess.Popen(
                pw_cmd, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._player = player
            assert player.stdin is not None

            # Stream in ~40ms chunks (24000 * 2 * 0.04 = 1920 bytes) for smooth RMS + instant stop
            chunk_size = 1920
            pos = 0
            total = len(pcm_data)
            try:
                while pos < total and not self._stop.is_set():
                    chunk = pcm_data[pos : pos + chunk_size]
                    pos += chunk_size
                    player.stdin.write(chunk)
                    player.stdin.flush()
                    if self.on_rms:
                        try:
                            self.on_rms(_pcm_rms(chunk))
                        except Exception:
                            pass
                player.stdin.close()
            except BrokenPipeError:
                pass
            rc = player.wait(timeout=30)
            return rc == 0 and not self._stop.is_set()
        except Exception:
            _kill_proc(self._decoder)
            _kill_proc(self._player)
            return False
        finally:
            self._decoder = None
            self._player = None
            if self.on_rms:
                try:
                    self.on_rms(0.0)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Fish Audio API (optional premium provider when FISH_API_KEY is set)
    # ------------------------------------------------------------------
    def _fish_api_key(self) -> str:
        val = (os.environ.get("FISH_API_KEY") or "").strip()
        if val:
            return val
        try:
            sec = paths.CONFIG_DIR / "secrets.env"
            if sec.is_file():
                for line in sec.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if s.startswith("FISH_API_KEY="):
                        return s.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
        return ""

    def _fish_cfg(self) -> dict:
        v = self._vcfg()
        try:
            speed = max(0.5, min(2.0, float(v.get("fish_speed", 0.95))))
        except (TypeError, ValueError):
            speed = 0.95
        return {
            "api_key": self._fish_api_key(),
            "model": str(v.get("fish_model") or "s2.1-pro-free"),
            "voice_en": str(v.get("fish_voice_en") or "14129c3e320149449d6bada6862f7338"),
            "voice_ar": str(v.get("fish_voice_ar") or "b26519ebdcd14bec967c020c5aabc927"),
            "sample_rate": int(v.get("fish_sample_rate") or 24000),
            "latency": str(v.get("fish_latency") or "balanced"),
            "speed": speed,
            "timeout": float(v.get("fish_timeout") or 10.0),
            "cooldown": float(v.get("fish_cooldown") or 120.0),
        }

    def _fish_ready(self, lang: str) -> bool:
        if time.monotonic() < self._fish_disabled_until:
            return False
        cfg = self._fish_cfg()
        if not cfg["api_key"]:
            return False
        return bool(cfg["voice_ar"] if lang == "ar" else cfg["voice_en"])

    def _fish_fetch_pcm(self, text: str, lang: str) -> bytes:
        """Synthesize full raw 24kHz s16le PCM via Fish Audio API (for phone calls/voice notes)."""
        cfg = self._fish_cfg()
        voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
        if not cfg["api_key"] or not voice:
            return b""
        payload = json.dumps({
            "text": text,
            "reference_id": voice,
            "format": "pcm",
            "sample_rate": cfg["sample_rate"],
            "latency": cfg["latency"],
            "prosody": {"speed": cfg["speed"], "volume": 0},
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.fish.audio/v1/tts",
            data=payload,
            headers={
                "Authorization": f"Bearer {cfg['api_key']}",
                "Content-Type": "application/json",
                "model": cfg["model"],
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=max(cfg["timeout"], 12.0)) as resp:
                pcm = resp.read()
            if pcm:
                self._last_provider = "fish"
                self._last_error = None
            return pcm
        except Exception as exc:
            self._last_error = f"fish: {type(exc).__name__}: {exc}"
            self._fish_disabled_until = time.monotonic() + cfg["cooldown"]
            return b""

    def _fish_speak(self, text: str, lang: str) -> bool:
        """Fish Audio TTS: stream raw PCM -> PipeWire playback. Barge-in aware."""
        cfg = self._fish_cfg()
        voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
        if not voice:
            return False
        player = shutil.which("pw-cat") or shutil.which("pw-play")
        if not player:
            return False
        payload = json.dumps({
            "text": text,
            "reference_id": voice,
            "format": "pcm",
            "sample_rate": cfg["sample_rate"],
            "latency": cfg["latency"],
            "prosody": {"speed": cfg["speed"], "volume": 0},
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.fish.audio/v1/tts",
            data=payload,
            headers={
                "Authorization": f"Bearer {cfg['api_key']}",
                "Content-Type": "application/json",
                "model": cfg["model"],
            },
            method="POST",
        )
        try:
            self._fish_proc = subprocess.Popen(
                [player, "--playback", "--raw", "--rate", str(cfg["sample_rate"]),
                 "--channels", "1", "--format", "s16", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            total = 0
            pcm = bytearray()
            with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
                while not self._stop.is_set():
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    pcm.extend(chunk)
                    self._fish_proc.stdin.write(chunk)  # type: ignore[union-attr]
                    self._fish_proc.stdin.flush()  # type: ignore[union-attr]
                    total += len(chunk)
                    if self.on_rms:
                        try:
                            self.on_rms(_pcm_rms(chunk))
                        except Exception:
                            pass
            self._fish_proc.stdin.close()  # type: ignore[union-attr]
            rc = self._fish_proc.wait(timeout=30)
            self._fish_proc = None
            ok = rc == 0 and total > 0 and not self._stop.is_set()
            if ok:
                self._last_provider = "fish"
                self._last_error = None
                try:
                    path = self._phrase_cache_path(text, lang)
                    tmp = path.with_suffix(".tmp")
                    with wave.open(str(tmp), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(cfg["sample_rate"])
                        wf.writeframes(bytes(pcm))
                    os.replace(tmp, path)
                except Exception:
                    pass
            return ok
        except Exception as exc:
            _kill_proc(self._fish_proc)
            self._fish_proc = None
            if self._stop.is_set() or isinstance(exc, BrokenPipeError):
                return False
            self._last_error = f"fish: {type(exc).__name__}: {exc}"
            self._fish_disabled_until = time.monotonic() + cfg["cooldown"]
            return False
        finally:
            if self.on_rms:
                try:
                    self.on_rms(0.0)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Piper (Local offline fallback)
    # ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()
        for p in (self._player, self._decoder, self._proc, self._fish_proc):
            _kill_proc(p)
        self._player = None
        self._decoder = None
        self._proc = None
        self._fish_proc = None
        if self.on_rms:
            try:
                self.on_rms(0.0)
            except Exception:
                pass

    def synthesize(self, text: str, lang: str, out: Path | str) -> bool:
        out_path = Path(out)
        voice = self.voice_for(lang)
        if not voice or not Path(voice).is_file() or not Path(PIPER).is_file():
            return False
        try:
            self._proc = subprocess.Popen(
                [PIPER, "-m", voice, "-f", str(out_path)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write(text.encode("utf-8"))
                self._proc.stdin.close()
                rc = self._proc.wait(timeout=90)
            except BrokenPipeError:
                rc = 1
            self._proc = None
            return rc == 0 and out_path.is_file() and out_path.stat().st_size > 44
        except (OSError, subprocess.TimeoutExpired):
            _kill_proc(self._proc)
            self._proc = None
            return False

    def _play(self, wav: Path) -> bool:
        pw_play = shutil.which("pw-play")
        paplay = shutil.which("paplay")
        if not pw_play and not paplay:
            return False
        vol = self._volume()
        if pw_play:
            argv = [pw_play, f"--volume={vol:.2f}", str(wav)]
        else:
            argv = [paplay, str(wav)]
        try:
            self._player = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            rc = self._player.wait()
            return rc == 0 and not self._stop.is_set()
        except OSError:
            return False
        finally:
            self._player = None

    def _emit_envelope(self, env: list[float], seconds: float) -> None:
        if not self.on_rms or not env:
            return
        start = time.monotonic()
        i = 0
        n = len(env)
        while i < n and not self._stop.is_set():
            elapsed = time.monotonic() - start
            target = int(elapsed * (n / max(0.1, seconds)))
            while i < min(target, n):
                try:
                    self.on_rms(env[i])
                except Exception:
                    return
                i += 1
            time.sleep(0.04)
        try:
            self.on_rms(0.0)
        except Exception:
            pass

    def _piper_speak_sentence(self, idx: int, sentence: str, lang: str) -> bool:
        if not self.available(lang):
            return False
        wav = self._tmpdir / f"s{idx}-{lang}-{hashlib.md5(sentence.encode()).hexdigest()[:8]}.wav"
        if not wav.exists():
            if not self.synthesize(sentence, lang, wav):
                return False
        env = wav_envelope(wav)
        seconds = len(env) / 25.0 if env else 2.0
        t = threading.Thread(target=self._emit_envelope, args=(env, seconds), daemon=True)
        t.start()
        ok = self._play(wav)
        t.join(timeout=1.0)
        if self.on_rms:
            try:
                self.on_rms(0.0)
            except Exception:
                pass
        if ok:
            self._last_provider = "piper"
        return ok

    # ------------------------------------------------------------------
    # Free Studio Voice APIs: Groq Orpheus (<300ms) & Google Gemini Native TTS
    # ------------------------------------------------------------------
    def _free_llm_key(self, provider_id: str, env_names: tuple[str, ...]) -> str:
        for name in env_names:
            val = (os.environ.get(name) or "").strip()
            if val:
                return val
        try:
            import base64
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

    def _groq_ready(self) -> bool:
        if time.monotonic() < self._groq_disabled_until:
            return False
        return bool(self._free_llm_key("groq-cloud", ("GROQ_API_KEY",)))

    def _groq_fetch_wav(self, text: str, lang: str) -> bytes:
        """Synthesize WAV audio via Groq CanopyLabs Orpheus studio TTS (free cloud API)."""
        import urllib.error

        key = self._free_llm_key("groq-cloud", ("GROQ_API_KEY",))
        if not key:
            return b""
        v = self._vcfg()
        if lang == "ar":
            model = "canopylabs/orpheus-arabic-saudi"
            voice = str(v.get("groq_voice_ar") or "fahad")
        else:
            model = "canopylabs/orpheus-v1-english"
            voice = str(v.get("groq_voice_en") or "troy")

        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/audio/speech",
            data=json.dumps({"model": model, "voice": voice, "input": text, "response_format": "wav"}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "JarvisRK800/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                wav_bytes = resp.read()
            if wav_bytes and len(wav_bytes) >= 200:
                self._last_provider = "groq-orpheus"
                self._last_error = None
                return wav_bytes
            return b""
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", "replace")[:200]
            self._last_error = f"groq_tts: HTTP {err.code}: {body}"
            self._groq_disabled_until = time.monotonic() + (600.0 if err.code == 400 else 90.0)
            return b""
        except Exception as exc:
            self._last_error = f"groq_tts: {type(exc).__name__}: {exc}"
            self._groq_disabled_until = time.monotonic() + 60.0
            return b""

    def _groq_speak(self, text: str, lang: str) -> bool:
        """Groq CanopyLabs Orpheus studio TTS (free tier, ultra-low latency)."""
        wav_bytes = self._groq_fetch_wav(text, lang)
        if not wav_bytes or self._stop.is_set():
            return False
        tmp = self._tmpdir / f"groq-{int(time.time() * 1000)}.wav"
        tmp.write_bytes(wav_bytes)
        try:
            return self._play_cached_wav(tmp)
        finally:
            tmp.unlink(missing_ok=True)

    def _gemini_has_key(self) -> bool:
        return bool(self._free_llm_key("google-ai-studio", ("GEMINI_API_KEY", "GOOGLE_API_KEY")))

    def _gemini_ready(self) -> bool:
        if time.monotonic() < self._gemini_disabled_until:
            return False
        return self._gemini_has_key()

    def _gemini_fetch_pcm(self, text: str, lang: str, *, force_retry: bool = False) -> bytes:
        import base64
        import urllib.error

        key = self._free_llm_key("google-ai-studio", ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
        if not key:
            return b""
        if force_retry:
            # Clear temporary cooldowns so Google AI Studio gets a fresh retry after Fish runs out
            self._gemini_disabled_until = 0.0
            self._gemini_model_cooldown.clear()
        v = self._vcfg()
        primary_model = str(v.get("gemini_model") or "gemini-3.8-flash-tts")
        voice = str(v.get("gemini_voice") or "Enceladus")
        models_to_try = [primary_model]
        for backup_m in (
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
            "gemini-3.1-flash-tts-preview",
            "gemini-2.5-flash-preview-tts",
        ):
            if backup_m not in models_to_try:
                models_to_try.append(backup_m)

        # IMPORTANT: Send ONLY the pure text to Gemini TTS — prepending English style
        # instructions causes Gemini 3.x TTS models to read the instruction out loud and
        # forces an English accent on Arabic text!
        payload_bytes = json.dumps({
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice},
                    }
                },
            },
        }).encode("utf-8")

        now = time.monotonic()
        for model in models_to_try:
            if not force_retry and now < self._gemini_model_cooldown.get(model, 0.0):
                continue
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            req = urllib.request.Request(
                url,
                data=payload_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=18.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                cands = data.get("candidates") or []
                if not cands:
                    continue
                parts = (cands[0].get("content") or {}).get("parts") or []
                chunks = []
                for p in parts:
                    inl = p.get("inlineData") or {}
                    if inl.get("data"):
                        chunks.append(base64.b64decode(inl["data"]))
                out = b"".join(chunks)
                if out:
                    return out
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", "replace")[:200]
                self._last_error = f"gemini_tts ({model}): HTTP {err.code}: {body}"
                if err.code == 429:
                    # Skip this exhausted quota pool for 3 min and immediately use next free Gemini TTS model
                    self._gemini_model_cooldown[model] = time.monotonic() + 180.0
                    continue
                if err.code in (404, 500, 502, 503, 504):
                    self._gemini_model_cooldown[model] = time.monotonic() + (600.0 if err.code == 404 else 45.0)
                    continue
                self._gemini_disabled_until = time.monotonic() + 60.0
                return b""
            except Exception as exc:
                self._last_error = f"gemini_tts ({model}): {type(exc).__name__}: {exc}"
                self._gemini_model_cooldown[model] = time.monotonic() + 30.0
                continue
        self._gemini_disabled_until = time.monotonic() + 60.0
        return b""

    def _play_raw_pcm_24k(self, pcm_data: bytes) -> bool:
        """Play 24 kHz mono s16le PCM directly via pw-cat with live RMS envelope."""
        pw_cat = shutil.which("pw-cat")
        if not pw_cat or not pcm_data:
            return False
        vol = self._volume()
        pw_cmd = [
            pw_cat, "--playback", "--raw",
            "--rate", "24000", "--channels", "1", "--format", "s16",
            f"--volume={vol:.2f}", "--latency", "30ms", "-",
        ]
        try:
            player = subprocess.Popen(
                pw_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self._player = player
            assert player.stdin is not None
            chunk_size = 1920  # 40 ms
            pos = 0
            total = len(pcm_data)
            try:
                while pos < total and not self._stop.is_set():
                    chunk = pcm_data[pos : pos + chunk_size]
                    pos += chunk_size
                    player.stdin.write(chunk)
                    player.stdin.flush()
                    if self.on_rms:
                        try:
                            self.on_rms(_pcm_rms(chunk))
                        except Exception:
                            pass
                player.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            rc = player.wait(timeout=30)
            return rc == 0 and not self._stop.is_set()
        except Exception:
            _kill_proc(self._player)
            return False
        finally:
            self._player = None
            if self.on_rms:
                try:
                    self.on_rms(0.0)
                except Exception:
                    pass

    def _gemini_synthesize_wav(self, text: str, lang: str, out_wav: Path) -> bool:
        pcm = self._gemini_fetch_pcm(text, lang)
        if not pcm or len(pcm) < 400:
            return False
        tmp = out_wav.with_suffix(".tmp.wav")
        try:
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(pcm)
            os.replace(tmp, out_wav)
            return True
        except Exception:
            tmp.unlink(missing_ok=True)
            return False

    def _gemini_speak(self, text: str, lang: str, *, force_retry: bool = False) -> bool:
        """Speak via Google Gemini Native Studio TTS (free AI Studio API)."""
        pcm = self._gemini_fetch_pcm(text, lang, force_retry=force_retry)
        if not pcm or self._stop.is_set():
            return False
        # Cache short phrases to disk WAV so repeats are 12ms instant!
        if len(text) <= 100:
            try:
                p = self._phrase_cache_path(text, lang)
                if not p.is_file():
                    tmp = p.with_suffix(".tmp.wav")
                    with wave.open(str(tmp), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(24000)
                        wf.writeframes(pcm)
                    os.replace(tmp, p)
            except Exception:
                pass
        ok = self._play_raw_pcm_24k(pcm)
        if ok:
            self._last_provider = "gemini-studio"
            self._last_error = None
        return ok

    # ------------------------------------------------------------------
    # Voicebox Local GPU Studio TTS (100% Free, Unlimited, EN + AR)
    # ------------------------------------------------------------------
    def _voicebox_cfg(self) -> tuple[str, str, str]:
        v = self._vcfg()
        url = str(v.get("voicebox_url") or "http://127.0.0.1:17493").rstrip("/")
        ven = str(v.get("voicebox_voice_en") or "Jarvis-George-EN")
        var = str(v.get("voicebox_voice_ar") or "Brian-Studio-AR")
        return url, ven, var

    def _voicebox_ready(self) -> bool:
        if time.monotonic() < self._voicebox_disabled_until:
            return False
        if not (shutil.which("pw-cat") or shutil.which("pw-play")):
            return False
        url, _, _ = self._voicebox_cfg()
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=0.6) as r:
                return r.status == 200
        except Exception:
            self._voicebox_disabled_until = time.monotonic() + 15.0
            return False

    def _voicebox_fetch_pcm(self, text: str, lang: str) -> bytes:
        url, ven, var = self._voicebox_cfg()
        voice = var if lang == "ar" else ven
        model = "chatterbox" if lang == "ar" else "kokoro"
        payload = json.dumps({
            "model": model,
            "voice": voice,
            "input": text,
            "response_format": "pcm",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/v1/audio/speech",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25.0) as r:
                return r.read()
        except Exception as exc:
            self._last_error = f"voicebox: {exc}"
            self._voicebox_disabled_until = time.monotonic() + 20.0
            return b""

    def _voicebox_synthesize_wav(self, text: str, lang: str, out_wav: Path) -> bool:
        """Synthesize via local Voicebox GPU and atomically write a 24 kHz mono WAV cache."""
        pcm = self._voicebox_fetch_pcm(text, lang)
        if not pcm or len(pcm) < 400:
            return False
        tmp = out_wav.with_suffix(".tmp.wav")
        try:
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(pcm)
            os.replace(tmp, out_wav)
            return True
        except Exception:
            tmp.unlink(missing_ok=True)
            return False

    def _voicebox_speak(self, text: str, lang: str) -> bool:
        """Speak via local Voicebox GPU studio server (100% free, zero API limits)."""
        pcm = self._voicebox_fetch_pcm(text, lang)
        if not pcm or len(pcm) < 400 or self._stop.is_set():
            return False
        if len(text) <= 100:
            try:
                p = self._phrase_cache_path(text, lang)
                if not p.is_file():
                    tmp = p.with_suffix(".tmp.wav")
                    with wave.open(str(tmp), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(24000)
                        wf.writeframes(pcm)
                    os.replace(tmp, p)
            except Exception:
                pass
        ok = self._play_raw_pcm_24k(pcm)
        if ok:
            self._last_provider = "voicebox-gpu"
            self._last_error = None
        return ok

    def prefetch_clause(self, sentence: str, lang: str) -> tuple[str, object]:
        """Pre-synthesize a single clause into a ready-to-play asset without blocking playback.

        Returns `(kind, payload)` where kind is `"wav"` (Path), `"pcm24k"` (bytes), or `"fallback"` (str).
        """
        eff_lang = detect_speech_lang(sentence, fallback=lang)
        v = self._vcfg()
        if not v.get("speak", True) or (eff_lang == "ar" and not v.get("arabic_tts_enabled", True)):
            return ("skip", None)
        cached = self._phrase_cache_path(sentence, eff_lang)
        if cached.is_file():
            return ("wav", cached)
        for provider in self._provider_chain(eff_lang):
            if self._stop.is_set():
                return ("skip", None)
            if provider == "voicebox":
                pcm = self._voicebox_fetch_pcm(sentence, eff_lang)
                if pcm and len(pcm) >= 400:
                    return ("pcm24k", (pcm, sentence, eff_lang))
            elif provider == "gemini":
                pcm = self._gemini_fetch_pcm(sentence, eff_lang)
                if pcm and len(pcm) >= 400:
                    return ("pcm24k", (pcm, sentence, eff_lang))
            else:
                return ("fallback", (sentence, eff_lang))
        return ("fallback", (sentence, eff_lang))

    # ------------------------------------------------------------------
    # unified speak pipeline with graceful online -> local fallback
    # ------------------------------------------------------------------
    def _provider_chain(self, lang: str) -> list[str]:
        pref = str(self._vcfg().get("tts_provider") or "voicebox").lower()
        if pref == "piper":
            return ["piper"]
        if pref == "voicebox":
            chain = []
            if self._voicebox_ready():
                chain.append("voicebox")
            if self._edge_ready():
                chain.append("edge")
            chain.append("piper")
            return chain
        if pref == "edge":
            chain = []
            if self._edge_ready():
                chain.append("edge")
            chain.append("piper")
            return chain
        if pref == "fish":
            # Cloud-first priority: Fish -> Gemini -> Groq -> Edge -> Local (Voicebox/Piper LAST!)
            chain = []
            if self._fish_ready(lang):
                chain.append("fish")
            if self._gemini_ready():
                chain.append("gemini")
            if self._groq_ready():
                chain.append("groq")
            if self._edge_ready():
                chain.append("edge")
            if self._voicebox_ready():
                chain.append("voicebox")
            chain.append("piper")
            return chain
        if pref == "gemini":
            # User preference: Google AI Studio Primary -> Fish Audio Secondary -> Retry Google if Fish runs out -> Groq -> Edge -> Local LAST
            chain = []
            if self._gemini_ready():
                chain.append("gemini")
            if self._fish_ready(lang):
                chain.append("fish")
            if self._gemini_has_key():
                chain.append("gemini_retry")
            if self._groq_ready():
                chain.append("groq")
            if self._edge_ready():
                chain.append("edge")
            if self._voicebox_ready():
                chain.append("voicebox")
            chain.append("piper")
            return chain
        # default ("groq" / "auto"): Google AI Studio -> Fish -> Retry Google -> Groq -> Edge -> Local DEAD LAST
        chain = []
        if pref == "groq" and self._groq_ready():
            chain.append("groq")
        if self._gemini_ready():
            chain.append("gemini")
        if self._fish_ready(lang):
            chain.append("fish")
        if self._gemini_has_key():
            chain.append("gemini_retry")
        if self._groq_ready() and "groq" not in chain:
            chain.append("groq")
        if self._edge_ready():
            chain.append("edge")
        if self._voicebox_ready():
            chain.append("voicebox")
        chain.append("piper")
        return chain

    def _phrase_cache_path(self, text: str, lang: str) -> Path:
        v = self._vcfg()
        pref = str(v.get("tts_provider") or "voicebox").lower()
        if pref == "voicebox":
            _, ven, var = self._voicebox_cfg()
            voice = f"voicebox:{var if lang == 'ar' else ven}"
            rate = "1.0"
        elif pref in ("gemini", "groq", "auto"):
            voice = f"gemini:{v.get('gemini_voice') or 'Fenrir'}"
            rate = "1.0"
        elif pref == "fish":
            cfg = self._fish_cfg()
            voice = f"fish:{cfg['voice_ar'] if lang == 'ar' else cfg['voice_en']}"
            rate = cfg["model"]
        else:
            cfg = self._edge_cfg()
            voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
            rate = cfg["rate"]
        key = hashlib.md5(f"{voice}|{rate}|{lang}|{text.strip()}".encode("utf-8")).hexdigest()[:16]
        return self._cache_dir / f"{lang}-{key}.wav"

    def _edge_synthesize_wav(self, text: str, lang: str, out_wav: Path) -> bool:
        """Synthesize text via Edge Neural TTS and save a 24 kHz mono WAV for instant playback."""
        cfg = self._edge_cfg()
        primary_voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
        backup_voice = "ar-SA-HamedNeural" if (lang == "ar" and primary_voice != "ar-SA-HamedNeural") else (
            "ar-JO-TaimNeural" if lang == "ar" else (
                "en-GB-ThomasNeural" if primary_voice != "en-GB-ThomasNeural" else "en-US-AndrewNeural"
            )
        )
        mp3_bytes = b""
        for voice in (primary_voice, backup_voice):
            if self._stop.is_set():
                return False
            try:
                mp3_bytes = self._edge_fetch_mp3(text, voice, cfg["rate"], cfg["timeout"])
                if mp3_bytes:
                    break
            except Exception:
                continue
        if not mp3_bytes:
            return False
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return False
        tmp = out_wav.with_suffix(".tmp.wav")
        try:
            proc = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", "pipe:0", "-ac", "1", "-ar", "24000", "-f", "wav", str(tmp),
                ],
                input=mp3_bytes,
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 100:
                os.replace(tmp, out_wav)
                return True
        except Exception:
            pass
        finally:
            tmp.unlink(missing_ok=True)
        return False

    def _play_cached_wav(self, wav: Path) -> bool:
        """Play a pre-rendered WAV in ~12 ms with live orb RMS envelope."""
        if not wav.is_file() or self._stop.is_set():
            return False
        env = wav_envelope(wav)
        seconds = len(env) / 25.0 if env else 1.2
        t = threading.Thread(target=self._emit_envelope, args=(env, seconds), daemon=True)
        t.start()
        ok = self._play(wav)
        t.join(timeout=0.5)
        if self.on_rms:
            try:
                self.on_rms(0.0)
            except Exception:
                pass
        return ok

    def _edge_prefetch_mp3(self, text: str, lang: str) -> bytes:
        cfg = self._edge_cfg()
        primary_voice = cfg["voice_ar"] if lang == "ar" else cfg["voice_en"]
        backup_voice = "ar-SA-HamedNeural" if (lang == "ar" and primary_voice != "ar-SA-HamedNeural") else (
            "ar-JO-TaimNeural" if lang == "ar" else (
                "en-GB-ThomasNeural" if primary_voice != "en-GB-ThomasNeural" else "en-US-AndrewNeural"
            )
        )
        for voice in (primary_voice, backup_voice):
            if self._stop.is_set():
                return b""
            try:
                mp3 = self._edge_fetch_mp3(text, voice, cfg["rate"], cfg["timeout"])
                if mp3:
                    return mp3
            except Exception:
                continue
        return b""

    def say(self, text: str, lang: str = "en", interruptible: bool = True) -> bool:
        """Speak text fast: instant WAV cache hit + parallel look-ahead sentence synthesis."""
        from concurrent.futures import ThreadPoolExecutor

        v = self._vcfg()
        if not v.get("speak", True):
            return True

        max_sentences = int((self.cfg.get("brain") or {}).get("max_reply_sentences", 3))
        sentences = split_sentences(text, max_len=max(120, max_sentences * 120))
        if not sentences:
            return True

        items: list[tuple[int, str, str]] = []
        for idx, sentence in enumerate(sentences):
            eff_lang = detect_speech_lang(sentence, fallback=lang)
            if eff_lang == "ar" and not v.get("arabic_tts_enabled", True):
                continue
            items.append((idx, sentence, eff_lang))
        if not items:
            return True

        with self._lock:
            self._stop.clear()
            pref = str(v.get("tts_provider") or "edge").lower()
            use_edge_prefetch = pref in ("edge", "auto", "") and self._edge_ready() and len(items) > 1
            pool = ThreadPoolExecutor(max_workers=2) if use_edge_prefetch else None
            futures: dict[int, object] = {}
            try:
                # Kick off parallel pre-synthesis for the first two sentences immediately
                if pool is not None:
                    for pos in range(min(2, len(items))):
                        _, s_txt, s_lang = items[pos]
                        if not self._phrase_cache_path(s_txt, s_lang).is_file():
                            futures[pos] = pool.submit(self._edge_prefetch_mp3, s_txt, s_lang)

                for pos, (idx, sentence, eff_lang) in enumerate(items):
                    if self._stop.is_set():
                        return False

                    # Queue look-ahead synthesis for sentence pos+1 while pos plays
                    if pool is not None and pos + 1 < len(items) and (pos + 1) not in futures:
                        _, nxt_txt, nxt_lang = items[pos + 1]
                        if not self._phrase_cache_path(nxt_txt, nxt_lang).is_file():
                            futures[pos + 1] = pool.submit(self._edge_prefetch_mp3, nxt_txt, nxt_lang)

                    # 0-ms instant disk WAV cache hit!
                    cached = self._phrase_cache_path(sentence, eff_lang)
                    if cached.is_file():
                        if self._play_cached_wav(cached):
                            self._last_provider = f"{pref}-cache"
                            continue

                    spoken = False
                    # Check if parallel prefetch already fetched MP3 bytes
                    fut = futures.pop(pos, None)
                    if fut is not None:
                        try:
                            mp3 = fut.result(timeout=self._edge_cfg()["timeout"] + 1.0)
                            if mp3 and not self._stop.is_set():
                                if self._play_mp3_bytes(mp3, volume=self._volume()):
                                    self._last_provider = "edge"
                                    self._last_error = None
                                    spoken = True
                        except Exception:
                            pass

                    if not spoken:
                        for provider in self._provider_chain(eff_lang):
                            if self._stop.is_set():
                                return False
                            if provider == "voicebox":
                                if self._voicebox_speak(sentence, eff_lang):
                                    spoken = True
                                    break
                            elif provider == "groq":
                                if self._groq_speak(sentence, eff_lang):
                                    spoken = True
                                    break
                            elif provider == "gemini":
                                if self._gemini_speak(sentence, eff_lang):
                                    spoken = True
                                    break
                            elif provider == "gemini_retry":
                                if self._gemini_speak(sentence, eff_lang, force_retry=True):
                                    spoken = True
                                    break
                            elif provider == "edge":
                                if self._edge_speak(sentence, eff_lang):
                                    spoken = True
                                    break
                            elif provider == "fish":
                                if self._fish_speak(sentence, eff_lang):
                                    spoken = True
                                    break
                            elif provider == "piper":
                                if self._piper_speak_sentence(idx, sentence, eff_lang):
                                    spoken = True
                                    break

                    if not spoken or self._stop.is_set():
                        return False
                    if not interruptible and self._stop.is_set():
                        return False
                return True
            finally:
                if pool is not None:
                    pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    # acknowledgements (110+ instant pre-cached neural voice clips)
    # ------------------------------------------------------------------
    def ack_path(self, key: str, lang: str, index: int = 0) -> Path | None:
        bank = ACKS.get(lang) or ACKS["en"]
        phrases = bank.get(key)
        if not phrases:
            return None
        phrase = phrases[index % len(phrases)]
        return self._phrase_cache_path(phrase, lang)

    def prewarm(self, keys: list[str] | None = None, *, all_phrases: bool = False, max_workers: int = 4) -> int:
        """Pre-render instant neural WAV voice clips cleanly (Voicebox GPU / Gemini / Edge)."""
        from concurrent.futures import ThreadPoolExecutor

        pref = str(self._vcfg().get("tts_provider") or "voicebox").lower()
        use_voicebox = pref in ("voicebox", "auto") and self._voicebox_ready()
        use_studio = (not use_voicebox) and pref in ("gemini", "groq", "auto") and self._gemini_ready()
        default_keys = ["yes", "onit", "cutting_in", "browsing"] if (use_voicebox or use_studio) else list(ACKS["en"].keys())
        keys = keys or default_keys
        langs = list(self._vcfg().get("languages", ["en", "ar"]))
        if "en" not in langs:
            langs.append("en")
        if "ar" not in langs and self._vcfg().get("arabic_tts_enabled", True):
            langs.append("ar")

        todo: list[tuple[str, str, Path]] = []
        for lang in langs:
            bank = ACKS.get(lang) or {}
            for key in keys:
                phrases = bank.get(key) or []
                subset = phrases[:2] if (use_voicebox or use_studio) else (phrases if all_phrases else phrases[:3])
                for phrase in subset:
                    p = self._phrase_cache_path(phrase, lang)
                    if not p.is_file():
                        todo.append((phrase, lang, p))

        if not todo:
            return 0

        def _render(item: tuple[str, str, Path]) -> int:
            phrase, lang, p = item
            if use_voicebox and self._voicebox_synthesize_wav(phrase, lang, p):
                return 1
            if use_studio and self._gemini_synthesize_wav(phrase, lang, p):
                return 1
            if self._edge_ready() and self._edge_synthesize_wav(phrase, lang, p):
                return 1
            if self.synthesize(phrase, lang, p):
                return 1
            return 0

        made = 0
        workers = 1 if (use_voicebox or use_studio) else max(1, max_workers)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(_render, todo):
                made += res
        return made

    def play_ack(self, key: str, lang: str = "en") -> bool:
        """Play a varied 0-ms pre-cached neural acknowledgement (never repeats back-to-back)."""
        if not self._vcfg().get("ack_enabled", True):
            return False
        self._stop.clear()
        eff_lang = lang if lang in ACKS else "en"
        bank = ACKS.get(eff_lang) or ACKS["en"]
        phrases = bank.get(key) or []
        if not phrases:
            return False

        # Find all cached WAVs for this category and rotate smoothly through them
        cached_list = [self._phrase_cache_path(ph, eff_lang) for ph in phrases]
        ready = [p for p in cached_list if p.is_file()]
        if ready:
            cur = self._ack_cursor.get((eff_lang, key), 0)
            chosen = ready[cur % len(ready)]
            self._ack_cursor[(eff_lang, key)] = (cur + 1) % len(ready)
            return self._play_cached_wav(chosen)

        # If nothing cached yet, render and cache the primary phrase on first use
        first_phrase = phrases[0]
        p0 = self._phrase_cache_path(first_phrase, eff_lang)
        pref = str(self._vcfg().get("tts_provider") or "voicebox").lower()
        if pref in ("voicebox", "auto") and self._voicebox_ready() and self._voicebox_synthesize_wav(first_phrase, eff_lang, p0):
            return self._play_cached_wav(p0)
        if self._gemini_ready() and self._gemini_synthesize_wav(first_phrase, eff_lang, p0):
            return self._play_cached_wav(p0)
        if self._edge_ready() and self._edge_synthesize_wav(first_phrase, eff_lang, p0):
            return self._play_cached_wav(p0)
        if self.synthesize(first_phrase, eff_lang, p0):
            return self._play_cached_wav(p0)
        return False

    def start_stream(self, lang: str = "en", on_speaking_start: Callable[[str], None] | None = None) -> "StreamSession":
        """Start a real-time 2-stage pipelined LLM-to-TTS streaming session."""
        return StreamSession(self, lang=lang, on_speaking_start=on_speaking_start)

    def cleanup(self) -> None:
        try:
            for f in self._tmpdir.glob("*"):
                f.unlink(missing_ok=True)
            self._tmpdir.rmdir()
        except OSError:
            pass


class StreamSession:
    """Real-time 2-stage pipelined clause streamer (zero gap between clauses + instant barge-in).

    Stage 1 (synth worker): synthesizes clause N+1 into PCM while Stage 2 (play worker)
    is actively playing clause N — eliminating inter-sentence silence completely!
    """

    _CLAUSE_RE = re.compile(r"(.+?[.!?؟\n]+)(?:\s+|$)", re.DOTALL)

    def __init__(self, speaker: Speaker, lang: str = "en", on_speaking_start: Callable[[str], None] | None = None):
        import queue as _q

        self.speaker = speaker
        self.lang = lang
        self.on_speaking_start = on_speaking_start
        self._clause_q: _q.Queue[str | None] = _q.Queue()
        self._audio_q: _q.Queue[tuple[str, str, object] | None] = _q.Queue(maxsize=4)
        self._buf = ""
        self._emitted_len = 0
        self._started_speaking = False
        self._closed = False
        self._aborted = threading.Event()
        self._lock = threading.Lock()
        self.speaker._stop.clear()
        self._synth_worker = threading.Thread(target=self._synth_run, daemon=True, name="tts-stream-synth")
        self._play_worker = threading.Thread(target=self._play_run, daemon=True, name="tts-stream-play")
        self._synth_worker.start()
        self._play_worker.start()

    def _synth_run(self) -> None:
        try:
            while True:
                item = self._clause_q.get()
                try:
                    if item is None or self._aborted.is_set():
                        return
                    if not item.strip():
                        continue
                    kind, payload = self.speaker.prefetch_clause(item, self.lang)
                    if self._aborted.is_set() or kind == "skip":
                        continue
                    self._audio_q.put((item, kind, payload))
                finally:
                    self._clause_q.task_done()
        finally:
            try:
                self._audio_q.put(None)
            except Exception:
                pass

    def _play_run(self) -> None:
        while True:
            entry = self._audio_q.get()
            try:
                if entry is None or self._aborted.is_set():
                    return
                clause, kind, payload = entry
                if not self._started_speaking:
                    self._started_speaking = True
                    if self.on_speaking_start:
                        try:
                            self.on_speaking_start(clause)
                        except Exception:
                            pass
                if self._aborted.is_set():
                    return
                if kind == "wav" and isinstance(payload, Path):
                    with self.speaker._lock:
                        if not self._aborted.is_set():
                            self.speaker._play_cached_wav(payload)
                elif kind == "pcm24k" and isinstance(payload, tuple):
                    pcm, s_txt, s_lang = payload
                    with self.speaker._lock:
                        if not self._aborted.is_set():
                            if self.speaker._play_raw_pcm_24k(pcm):
                                self.speaker._last_provider = "voicebox-gpu"
                                self.speaker._last_error = None
                                if len(s_txt) <= 100:
                                    try:
                                        cp = self.speaker._phrase_cache_path(s_txt, s_lang)
                                        if not cp.is_file():
                                            tmp = cp.with_suffix(".tmp.wav")
                                            with wave.open(str(tmp), "wb") as wf:
                                                wf.setnchannels(1)
                                                wf.setsampwidth(2)
                                                wf.setframerate(24000)
                                                wf.writeframes(pcm)
                                            os.replace(tmp, cp)
                                    except Exception:
                                        pass
                elif kind == "fallback" and isinstance(payload, tuple):
                    s_txt, s_lang = payload
                    if not self._aborted.is_set():
                        self.speaker.say(s_txt, s_lang)
            finally:
                self._audio_q.task_done()

    def feed(self, delta_or_chunk: str) -> None:
        """Feed streaming partial text chunks from the LLM."""
        if not delta_or_chunk or self._aborted.is_set():
            return
        with self._lock:
            if self._closed:
                return
            self._buf += str(delta_or_chunk)
            while True:
                m = self._CLAUSE_RE.match(self._buf)
                if m:
                    clause = clean_for_speech(m.group(1))
                    self._buf = self._buf[m.end():]
                    if len(clause) >= 3:
                        self._emitted_len += len(clause)
                        self._clause_q.put(clause)
                    continue
                # Ultra-fast first audio: flush on comma/dash after 28 chars, or clean word break after 44 chars
                if not self._started_speaking and len(self._buf) >= 30:
                    comma = re.search(r"[,،;؛—:]\s+", self._buf)
                    if comma and comma.start() >= 14:
                        clause = clean_for_speech(self._buf[: comma.end()])
                        self._buf = self._buf[comma.end():]
                        if clause:
                            self._emitted_len += len(clause)
                            self._clause_q.put(clause)
                        continue
                    if len(self._buf) >= 48:
                        sp = self._buf.rfind(" ", 24, 48)
                        if sp > 18:
                            clause = clean_for_speech(self._buf[:sp])
                            self._buf = self._buf[sp:].lstrip()
                            if clause:
                                self._emitted_len += len(clause)
                                self._clause_q.put(clause)
                            continue
                break

    def finish(self, final_text: str = "") -> bool:
        """Flush remaining tail (or full text if provider did not stream) and wait for audio to finish."""
        with self._lock:
            self._closed = True
            rem = clean_for_speech(self._buf)
            self._buf = ""
            if not self._aborted.is_set():
                if rem:
                    self._emitted_len += len(rem)
                    self._clause_q.put(rem)
                elif self._emitted_len == 0 and final_text:
                    cleaned = clean_for_speech(final_text)
                    if cleaned:
                        self._clause_q.put(cleaned)
            self._clause_q.put(None)
        self._synth_worker.join(timeout=60.0)
        self._play_worker.join(timeout=60.0)
        return self._started_speaking or self._emitted_len > 0

    def abort(self) -> None:
        self._aborted.set()
        with self._lock:
            self._closed = True
            self._buf = ""
            for q_obj in (self._clause_q, self._audio_q):
                while not q_obj.empty():
                    try:
                        q_obj.get_nowait()
                        q_obj.task_done()
                    except Exception:
                        break
            try:
                self._clause_q.put_nowait(None)
            except Exception:
                pass
            try:
                self._audio_q.put_nowait(None)
            except Exception:
                pass
        self.speaker.stop()
        # Never block barge-in waiting on an in-flight HTTP synth request;
        # _synth_worker is a daemon thread and drops any late result via _aborted.
        self._play_worker.join(timeout=0.08)
