"""Local wake-word detection: openWakeWord + Vosk grammar spotting.

Both engines run fully offline. No audio ever leaves the machine.

* "Hey JARVIS" -> openWakeWord pre-trained `hey_jarvis` model (int16 PCM)
* "OK JARVIS"  -> Vosk small model restricted to a tiny grammar (energy-gated)

The two detectors share one microphone stream, so CPU cost stays very low.
When paused, the microphone stream is released cleanly so idle CPU is 0%.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable

import numpy as np

from .. import paths
from . import capture

MODEL_DIR = paths.DATA_DIR / "models"
VOSK_DIR = MODEL_DIR / "vosk-model-small-en-us-0.15"
VOSK_URL = "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"

PHRASES = {"hey_jarvis": "Hey Jarvis", "ok_jarvis": "OK Jarvis"}

# Skip Vosk decoding on near-silent frames to avoid burning CPU on ambient hum.
_VOSK_MIN_RMS = 45.0


class WakeError(RuntimeError):
    pass


class WakeDetector(threading.Thread):
    def __init__(
        self,
        cfg: dict,
        on_wake: Callable[[str], None],
        on_error: Callable[[str], None] | None = None,
        on_level: Callable[[float], None] | None = None,
    ):
        super().__init__(name="wake", daemon=True)
        self.cfg = cfg
        self.on_wake = on_wake
        self.on_error = on_error
        self.on_level = on_level
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._cooldown_until = 0.0
        self._oww = None
        self._oww_key: str | None = None
        self._vosk = None
        self._ready = threading.Event()
        self._status = "starting"
        self._vosk_silent_frames = 0

    # ------------------------------------------------------------------
    @property
    def status(self) -> str:
        return self._status

    def ready(self, timeout: float = 0) -> bool:
        return self._ready.wait(timeout)

    def pause(self) -> None:
        self._paused.set()
        self._status = "paused"

    def resume(self) -> None:
        self._paused.clear()
        self._cooldown_until = 0.0
        self._status = "listening"

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    def _load_engines(self) -> None:
        wake_cfg = self.cfg.get("wake", {})
        if wake_cfg.get("hey_jarvis", True):
            try:
                import warnings
                import openwakeword
                from openwakeword.model import Model

                model_path = openwakeword.models["hey_jarvis"]["model_path"]
                # openWakeWord 0.4.x uses wakeword_model_paths (NOT wakeword_models)
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", message=".*CUDAExecutionProvider.*")
                    try:
                        model = Model(wakeword_model_paths=[model_path], ncpu=1)
                    except TypeError:
                        model = Model(wakeword_models=[model_path], inference_framework="onnx")
                self._oww = model
                keys = list(getattr(model, "models", {}).keys())
                self._oww_key = next((k for k in keys if "jarvis" in k.lower()), keys[0] if keys else None)
            except Exception as exc:
                self._status = f"oww unavailable: {type(exc).__name__}"
                if self.on_error:
                    self.on_error(f"Hey Jarvis detector unavailable: {exc}")

        if wake_cfg.get("ok_jarvis", True):
            if not VOSK_DIR.is_dir():
                self._status = "vosk model missing"
                if self.on_error:
                    self.on_error(
                        "OK Jarvis detector needs the Vosk model. Run: jarvis-rk-800 setup-wake"
                    )
            else:
                try:
                    from vosk import KaldiRecognizer, Model as VoskModel, SetLogLevel

                    SetLogLevel(-1)
                    vm = VoskModel(str(VOSK_DIR))
                    rec = KaldiRecognizer(vm, capture.RATE, json.dumps(["hey jarvis", "ok jarvis", "[unk]"]))
                    rec.SetWords(False)
                    self._vosk = (vm, rec)
                except Exception as exc:
                    self._status = f"vosk unavailable: {type(exc).__name__}"
                    if self.on_error:
                        self.on_error(f"OK Jarvis detector unavailable: {exc}")

        parts = []
        if self._oww:
            parts.append("hey jarvis")
        if self._vosk:
            parts.append("ok jarvis")
        self._status = "listening for " + " + ".join(parts) if parts else "no wake engine"
        self._ready.set()

    # ------------------------------------------------------------------
    def run(self) -> None:
        self._load_engines()
        if not self._oww and not self._vosk:
            return

        backoff = 1.0
        while not self._stop.is_set():
            if self._paused.is_set():
                self._status = "paused"
                self._stop.wait(0.2)
                continue

            stream = None
            try:
                stream = capture.CaptureStream(
                    self.cfg.get("voice", {}).get("mic_source", "")
                ).open()
                backoff = 1.0
                self._status = "listening"
                while not self._stop.is_set() and not self._paused.is_set():
                    frame = stream.read_frame()
                    if self._paused.is_set() or self._stop.is_set():
                        break
                    if self.on_level:
                        try:
                            self.on_level(capture.level(frame))
                        except Exception:
                            pass
                    if time.monotonic() < self._cooldown_until:
                        continue
                    self._feed(frame)
            except Exception as exc:
                self._status = f"mic error: {type(exc).__name__}"
                if self.on_error:
                    self.on_error(f"Microphone problem: {exc}")
                if self._stop.wait(backoff):
                    break
                backoff = min(10.0, backoff * 2)
            finally:
                if stream is not None:
                    stream.close()

    # ------------------------------------------------------------------
    def _feed(self, frame: np.ndarray) -> None:
        wake_cfg = self.cfg.get("wake", {})
        if not wake_cfg.get("enabled", True):
            return

        # ---- openWakeWord (expects int16 PCM @ 16 kHz) --------------
        if self._oww is not None and wake_cfg.get("hey_jarvis", True):
            try:
                scores = self._oww.predict(frame.astype(np.int16))
                if self._oww_key and self._oww_key in scores:
                    score = float(scores[self._oww_key])
                else:
                    score = max((float(v) for v in scores.values()), default=0.0)
                if score >= float(wake_cfg.get("sensitivity", 0.55)):
                    self._trigger("hey_jarvis", score)
                    return
            except Exception:
                pass

        # ---- Vosk grammar spotter (energy-gated for low CPU) --------
        if self._vosk is not None and wake_cfg.get("ok_jarvis", True):
            frame_rms = capture.rms(frame)
            _model, rec = self._vosk
            if frame_rms < _VOSK_MIN_RMS:
                self._vosk_silent_frames += 1
                # Reset partial state after ~1.2s of silence so stale partials don't stick
                if self._vosk_silent_frames == 15:
                    try:
                        rec.Reset()
                    except Exception:
                        pass
                return
            self._vosk_silent_frames = 0
            raw = frame.astype("<i2").tobytes()
            try:
                if rec.AcceptWaveform(raw):
                    text = json.loads(rec.Result()).get("text", "")
                else:
                    # Wait for finalized phrase instead of noisy partial triggers
                    text = ""
                text = f" {text.strip()} "
                if " ok jarvis " in text:
                    self._trigger("ok_jarvis", 1.0)
                elif " hey jarvis " in text and self._oww is None:
                    self._trigger("hey_jarvis", 1.0)
            except Exception:
                pass

    def _trigger(self, key: str, score: float) -> None:
        self._cooldown_until = time.monotonic() + 2.5
        if self._oww is not None:
            try:
                self._oww.reset()
            except Exception:
                pass
        if self._vosk is not None:
            try:
                self._vosk[1].Reset()
            except Exception:
                pass
        try:
            self.on_wake(key)
        except Exception:
            pass


# --------------------------------------------------------------------------
# one-time model download (explicit, user-initiated)
# --------------------------------------------------------------------------
def vosk_installed() -> bool:
    return VOSK_DIR.is_dir() and any(VOSK_DIR.iterdir())


def install_vosk(progress: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Download + unzip the small English Vosk model (~40 MB)."""
    import urllib.request
    import zipfile

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if vosk_installed():
        return True, f"already installed at {VOSK_DIR}"

    tmp = MODEL_DIR / "vosk.zip"
    try:
        if progress:
            progress(f"downloading {VOSK_URL}")
        urllib.request.urlretrieve(VOSK_URL, tmp)
        if progress:
            progress("extracting")
        with zipfile.ZipFile(tmp) as zf:
            zf.extractall(MODEL_DIR)
        tmp.unlink(missing_ok=True)
        if not vosk_installed():
            return False, "extracted, but the model directory is missing"
        return True, f"installed at {VOSK_DIR}"
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        return False, f"{type(exc).__name__}: {exc}"
