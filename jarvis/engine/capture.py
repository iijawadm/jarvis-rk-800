"""Microphone capture via PipeWire (pw-cat) with energy-based VAD."""
from __future__ import annotations

import math
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Callable

import numpy as np

RATE = 16000
FRAME = 1280          # 80 ms, openWakeWord's native frame
BYTES_PER_FRAME = FRAME * 2
AEC_SOURCE_NAME = "jarvis_aec_source"
_AEC_CACHE: tuple[float, bool] = (0.0, False)


def has_pipewire_aec(force: bool = False) -> bool:
    """Check if PipeWire WebRTC Echo-Cancelled source (`jarvis_aec_source`) is live."""
    global _AEC_CACHE
    now = time.monotonic()
    if not force and (now - _AEC_CACHE[0]) < 25.0:
        return _AEC_CACHE[1]
    found = False
    for argv in (
        ["pactl", "list", "short", "sources"],
        ["wpctl", "status"],
    ):
        exe = shutil.which(argv[0])
        if not exe:
            continue
        try:
            res = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, timeout=1.5)
            if res.returncode == 0 and AEC_SOURCE_NAME in res.stdout:
                found = True
                break
        except Exception:
            continue
    _AEC_CACHE = (now, found)
    return found


def resolve_mic_source(preferred: str = "", use_aec: bool = True) -> tuple[str, bool]:
    """Return `(device_target, aec_active)`. Prefers explicit user mic, else PipeWire WebRTC AEC."""
    pref = str(preferred or "").strip()
    if pref:
        return pref, (AEC_SOURCE_NAME in pref)
    if use_aec and has_pipewire_aec():
        return AEC_SOURCE_NAME, True
    return "", False


def speech_band_ratio(frame: np.ndarray) -> float:
    """Return fraction of frame energy in human voice band (250..3400 Hz) to reject desk thumps/clicks."""
    if frame.size < 64:
        return 0.0
    sig = frame.astype(np.float32)
    sig = sig - float(np.mean(sig))
    spec = np.abs(np.fft.rfft(sig)) ** 2
    total = float(np.sum(spec))
    if total <= 1e-6:
        return 0.0
    freqs = np.fft.rfftfreq(sig.size, d=1.0 / RATE)
    mask = (freqs >= 250.0) & (freqs <= 3400.0)
    return float(np.sum(spec[mask]) / total)


class CaptureError(RuntimeError):
    pass


def _pw_cat() -> str:
    exe = shutil.which("pw-cat") or shutil.which("pw-record")
    if not exe:
        raise CaptureError("pw-cat/pw-record not found (PipeWire tools missing)")
    return exe


class CaptureStream:
    """Continuous 16 kHz mono s16 stream from the default (or chosen) source."""

    def __init__(self, device: str = ""):
        self.device = device
        self._proc: subprocess.Popen | None = None
        self._errf = tempfile.TemporaryFile()

    def open(self) -> "CaptureStream":
        exe = _pw_cat()
        # CRITICAL: `--raw` forces raw little-endian s16le PCM. Without `--raw`,
        # `pw-cat --record -` emits a big-endian Sun `.au` (`.snd`) stream which
        # byte-swaps every sample when decoded as `<i2`!
        argv = [exe, "--record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16"]
        if self.device:
            argv += ["--target", self.device]
        argv.append("-")
        self._errf.seek(0)
        self._errf.truncate()
        self._errf.seek(0)
        self._proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=self._errf,
            bufsize=0, start_new_session=True,
        )
        return self

    def last_error(self) -> str:
        """Tail of stderr captured from the pw-cat process (empty if none)."""
        try:
            self._errf.seek(0)
            data = self._errf.read().decode("utf-8", "replace").strip()
            return data[-400:]
        except Exception:
            return ""

    def read(self, nbytes: int) -> bytes:
        if not self._proc or not self._proc.stdout:
            raise CaptureError("capture stream not open")
        chunks = []
        remaining = nbytes
        while remaining > 0:
            chunk = self._proc.stdout.read(remaining)
            if not chunk:
                err = self.last_error() if self._errf else ""
                raise CaptureError(f"microphone stream ended{(': ' + err) if err else ''}")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def read_frame(self) -> np.ndarray:
        raw = self.read(BYTES_PER_FRAME)
        return np.frombuffer(raw, dtype="<i2")

    def close(self) -> None:
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
        try:
            self._errf.close()
        except Exception:
            pass
        self._errf = tempfile.TemporaryFile()

    def __enter__(self):
        return self.open()

    def __exit__(self, *_exc):
        self.close()


def rms(frame: np.ndarray) -> float:
    if frame.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))


def level(frame: np.ndarray) -> float:
    """0..1 perceptual level for the orb."""
    r = rms(frame)
    if r <= 0:
        return 0.0
    return max(0.0, min(1.0, (math.log10(r + 1) - 1.4) / 2.6))


def record_utterance(
    stream: CaptureStream,
    *,
    max_seconds: float = 120.0,
    silence_ms: int = 700,
    start_timeout: float | None = 8.0,
    on_frame: Callable[[np.ndarray], None] | None = None,
    speech_threshold: float | None = None,
    cancel: "threading.Event | None" = None,
) -> tuple[np.ndarray, dict]:
    """Record one utterance with hysteresis VAD and adaptive noise-floor tracking.

    - Discards USB startup pop (frame 0).
    - Requires 2 consecutive voice frames above `start_thresh` to begin recording
      so fan hum and clicks never trigger false captures.
    - Stops IMMEDIATELY after `silence_ms` (~700 ms) of real silence once you finish
      speaking — never artificially waits for a 12-second timeout.
    - If `start_timeout` is None or <= 0 (Live Talk mode), waits indefinitely for
      your next utterance without timing out until cancelled.
    """
    from collections import deque

    frames: list[np.ndarray] = []
    pre_roll: deque[np.ndarray] = deque(maxlen=4)  # 320 ms pre-roll so first syllable is never clipped
    start = time.monotonic()
    speak_start: float | None = None
    silence_start: float | None = None
    spoke = False
    consec_voice = 0

    # Drop frame 0 (USB mics like Leviosa Max emit a large ~900+ RMS startup DC pop)
    try:
        if cancel is None or not cancel.is_set():
            _ = stream.read_frame()
    except Exception:
        pass

    # Sample 3 frames (240 ms) to establish initial ambient noise floor
    calib: list[float] = []
    for _ in range(3):
        if cancel is not None and cancel.is_set():
            break
        f = stream.read_frame()
        pre_roll.append(f)
        calib.append(rms(f))
    ambient = float(np.median(calib)) if calib else 80.0
    ambient = min(ambient, 160.0)

    while True:
        if cancel is not None and cancel.is_set():
            spoke = False
            break
        frame = stream.read_frame()
        now = time.monotonic()
        if on_frame:
            on_frame(frame)

        r = rms(frame)
        if speech_threshold is not None:
            start_thresh = float(speech_threshold)
            end_thresh = max(start_thresh * 0.78, 80.0)
        else:
            start_thresh = max(ambient * 2.4, 185.0)
            end_thresh = max(ambient * 1.85, 145.0)

        if not spoke:
            if r > start_thresh:
                consec_voice += 1
                pre_roll.append(frame)
                if consec_voice >= 2:
                    spoke = True
                    speak_start = now
                    silence_start = None
                    frames.extend(pre_roll)
                    pre_roll.clear()
            else:
                consec_voice = 0
                pre_roll.append(frame)
                # Slowly track quiet ambient noise while idle so room hum never triggers speech
                ambient = min(160.0, ambient * 0.94 + min(r, 160.0) * 0.06)
        else:
            frames.append(frame)
            if r > end_thresh:
                silence_start = None
            else:
                if silence_start is None:
                    silence_start = now
                elif (now - silence_start) * 1000.0 >= silence_ms:
                    break

        if not spoke and start_timeout is not None and start_timeout > 0 and (now - start > start_timeout):
            break
        if spoke and speak_start is not None and (now - speak_start > max_seconds):
            break

    audio = (np.concatenate(frames) if frames else np.zeros(0, dtype="<i2")).astype(np.float32) / 32768.0
    final_thresh = float(speech_threshold) if speech_threshold is not None else max(ambient * 2.4, 185.0)
    stats = {
        "spoke": spoke,
        "seconds": round(len(audio) / RATE, 2),
        "noise_floor": round(ambient, 1),
        "threshold": round(final_thresh, 1),
        "peak": round(float(np.max(np.abs(audio))) if audio.size else 0.0, 3),
    }
    return audio, stats


def record_fixed(seconds: float) -> tuple[np.ndarray, dict]:
    """Record a fixed duration (used by the wizard / mic test)."""
    with CaptureStream() as stream:
        frames = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            frames.append(stream.read_frame())
    audio = (np.concatenate(frames) if frames else np.zeros(0, dtype="<i2")).astype(np.float32) / 32768.0
    return audio, {"seconds": round(len(audio) / RATE, 2),
                   "peak": round(float(np.max(np.abs(audio))) if audio.size else 0.0, 3)}


class DuplexAudioHub:
    """Continuous full-duplex Live Talk microphone hub (Fish Audio Live 3 style).

    Keeps ONE PipeWire CaptureStream open (auto-selecting PipeWire WebRTC AEC
    `jarvis_aec_source` when active) for the entire Live Talk session:
    - Zero reopen latency / zero USB startup DC pop between turns.
    - While Jarvis is speaking/thinking, continuously watches for real human barge-in
      and fires `on_barge_in` in <240 ms with a 480 ms pre-roll so zero syllables are lost.
    - While the user is speaking, supports non-blocking mid-speech interjection callbacks so
      Jarvis can proactively jump in / cut in naturally when a command or long turn is ready.
    """

    def __init__(
        self,
        device: str = "",
        *,
        use_aec: bool = True,
        barge_in_threshold: float = 280.0,
        on_level: Callable[[float], None] | None = None,
    ):
        self.target, self.aec_active = resolve_mic_source(device, use_aec=use_aec)
        self.barge_in_threshold = float(barge_in_threshold)
        self.on_level = on_level

        self._stream: CaptureStream | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frames_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=256)
        self._pre_roll: deque[np.ndarray] = deque(maxlen=6)  # 480 ms
        self._lock = threading.Lock()
        self._ambient = 85.0
        self._mode = "idle"  # "idle" | "listening" | "watch_barge_in"
        self._speaker_active_fn: Callable[[], bool] | None = None
        self._on_barge_in: Callable[[], None] | None = None
        self._barge_event = threading.Event()
        self._barge_seed: list[np.ndarray] = []
        self._barge_consec = 0
        self._barge_armed_at = 0.0
        self._error: str | None = None

    def start(self) -> "DuplexAudioHub":
        self._stop.clear()
        self._stream = CaptureStream(self.target).open()
        # Drop frame 0 (USB startup DC pop) and calibrate ambient floor quickly (240 ms)
        calib: list[float] = []
        try:
            _ = self._stream.read_frame()
            for _ in range(3):
                f = self._stream.read_frame()
                self._pre_roll.append(f)
                calib.append(rms(f))
        except Exception as exc:
            self.close()
            raise CaptureError(str(exc)) from exc
        if calib:
            self._ambient = min(160.0, float(np.median(calib)))
        self._thread = threading.Thread(target=self._reader_loop, daemon=True, name="duplex-mic-hub")
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def __enter__(self) -> "DuplexAudioHub":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.close()

    def arm_barge_in(
        self,
        *,
        on_barge_in: Callable[[], None],
        speaker_active: Callable[[], bool],
        grace_sec: float = 0.25,
    ) -> threading.Event:
        """Watch continuously for user speech interrupting Jarvis."""
        with self._lock:
            self._barge_event.clear()
            self._barge_seed = []
            self._barge_consec = 0
            self._on_barge_in = on_barge_in
            self._speaker_active_fn = speaker_active
            self._barge_armed_at = time.monotonic() + max(0.05, grace_sec)
            self._mode = "watch_barge_in"
        return self._barge_event

    def disarm_barge_in(self) -> list[np.ndarray]:
        with self._lock:
            self._mode = "idle"
            self._on_barge_in = None
            self._speaker_active_fn = None
            seed = list(self._barge_seed)
            self._barge_seed = []
            return seed

    def _drain_queue(self) -> None:
        while True:
            try:
                self._frames_q.get_nowait()
            except queue.Empty:
                return

    def _reader_loop(self) -> None:
        assert self._stream is not None
        while not self._stop.is_set():
            try:
                frame = self._stream.read_frame()
            except CaptureError as exc:
                self._error = str(exc)
                self._stop.set()
                return
            except Exception as exc:
                self._error = str(exc)
                self._stop.set()
                return

            r = rms(frame)
            with self._lock:
                mode = self._mode
                ambient = self._ambient
                self._pre_roll.append(frame)

                if mode == "listening":
                    try:
                        self._frames_q.put_nowait(frame)
                    except queue.Full:
                        try:
                            self._frames_q.get_nowait()
                            self._frames_q.put_nowait(frame)
                        except queue.Empty:
                            pass
                elif mode == "watch_barge_in":
                    now = time.monotonic()
                    if now >= self._barge_armed_at and not self._barge_event.is_set():
                        spk_on = bool(self._speaker_active_fn and self._speaker_active_fn())
                        if self.aec_active:
                            # Real WebRTC AEC removes Jarvis's voice -> require sustained clear speech so breaths/clicks never cancel replies
                            thresh = max(ambient * 3.0, max(self.barge_in_threshold, 420.0) if spk_on else 480.0)
                            need_frames = 4 if spk_on else 5
                            min_ratio = 0.45 if spk_on else 0.48
                        else:
                            # Software fallback without AEC -> require stronger close-mic speech
                            thresh = max(ambient * 4.0, max(self.barge_in_threshold * 2.4, 680.0) if spk_on else 520.0)
                            need_frames = 5 if spk_on else 5
                            min_ratio = 0.50 if spk_on else 0.48

                        if r > thresh and speech_band_ratio(frame) >= min_ratio:
                            self._barge_consec += 1
                            if self._barge_consec >= need_frames:
                                self._barge_seed = list(self._pre_roll)
                                self._barge_event.set()
                                self._mode = "listening"
                                cb = self._on_barge_in
                                if cb:
                                    threading.Thread(target=cb, daemon=True, name="barge-in-cb").start()
                        else:
                            self._barge_consec = 0
                            if not spk_on:
                                self._ambient = min(900.0, ambient * 0.94 + min(r, 900.0) * 0.06)
                else:
                    # Idle ambient floor tracking
                    self._ambient = min(900.0, ambient * 0.94 + min(r, 900.0) * 0.06)

            if self.on_level and mode == "listening":
                try:
                    self.on_level(level(frame))
                except Exception:
                    pass

    def collect_utterance(
        self,
        *,
        seed_frames: list[np.ndarray] | None = None,
        max_seconds: float = 120.0,
        silence_ms: int = 850,
        start_timeout: float | None = None,
        cancel: threading.Event | None = None,
        on_mid_speech_check: Callable[[np.ndarray, float], str | None] | None = None,
        interject_after_sec: float = 5.5,
    ) -> tuple[np.ndarray, dict]:
        """Collect one user utterance from the live continuous stream.

        - If `seed_frames` is provided (from a barge-in), starts immediately in `spoke=True`
          with zero clipped initial syllables!
        - If `on_mid_speech_check` is provided, runs non-blocking mid-speech checks after a
          natural micro-pause (>=240 ms) or sustained speech (> `interject_after_sec`), allowing
          Jarvis to proactively cut in when an actionable command or long turn is detected.
        """
        frames: list[np.ndarray] = []
        local_pre: deque[np.ndarray] = deque(maxlen=5)
        start = time.monotonic()
        speak_start: float | None = None
        silence_start: float | None = None
        spoke = False
        consec_voice = 0
        interjected = False
        interject_text = ""

        interject_ev = threading.Event()
        interject_lock = threading.Lock()
        check_inflight = [False]
        last_check_ts = [0.0]

        with self._lock:
            self._drain_queue()
            self._mode = "listening"
            ambient = self._ambient

        if seed_frames:
            frames.extend(seed_frames)
            spoke = True
            speak_start = time.monotonic() - (len(seed_frames) * FRAME / RATE)

        def _spawn_mid_check(audio_snap: np.ndarray, dur_s: float) -> None:
            nonlocal interject_text
            try:
                res = on_mid_speech_check(audio_snap, dur_s) if on_mid_speech_check else None
                if res and str(res).strip():
                    with interject_lock:
                        if not interject_ev.is_set():
                            interject_text = str(res).strip()
                            interject_ev.set()
            finally:
                check_inflight[0] = False

        try:
            while not self._stop.is_set():
                if cancel is not None and cancel.is_set():
                    spoke = False
                    break
                if interject_ev.is_set():
                    interjected = True
                    break
                try:
                    frame = self._frames_q.get(timeout=0.15)
                except queue.Empty:
                    if self._error:
                        raise CaptureError(self._error)
                    now = time.monotonic()
                    if not spoke and start_timeout is not None and start_timeout > 0 and (now - start > start_timeout):
                        break
                    continue

                now = time.monotonic()
                r = rms(frame)
                start_thresh = max(ambient * 2.5, 220.0)
                end_thresh = max(ambient * 1.85, 160.0)

                if not spoke:
                    if r > start_thresh:
                        consec_voice += 1
                        local_pre.append(frame)
                        if consec_voice >= 2:
                            spoke = True
                            speak_start = now
                            silence_start = None
                            frames.extend(local_pre)
                            local_pre.clear()
                    else:
                        consec_voice = 0
                        local_pre.append(frame)
                        ambient = min(900.0, ambient * 0.94 + min(r, 900.0) * 0.06)
                        with self._lock:
                            self._ambient = ambient
                else:
                    frames.append(frame)
                    spoken_dur = now - (speak_start or now)
                    if r > end_thresh:
                        silence_start = None
                    else:
                        if silence_start is None:
                            silence_start = now
                        elif (now - silence_start) * 1000.0 >= silence_ms:
                            break

                    # Proactive Jarvis cut-in check (non-blocking):
                    # Triggered either on a brief breath pause (>=220 ms) after >=2.4 s of speech,
                    # OR continuously once user passes `interject_after_sec` (default 5.5 s).
                    if on_mid_speech_check and not check_inflight[0] and (now - last_check_ts[0]) >= 2.0:
                        micro_pause = silence_start is not None and (now - silence_start) >= 0.22
                        if (spoken_dur >= 2.4 and micro_pause) or spoken_dur >= interject_after_sec:
                            check_inflight[0] = True
                            last_check_ts[0] = now
                            snap = np.concatenate(frames).astype(np.float32) / 32768.0
                            threading.Thread(
                                target=_spawn_mid_check,
                                args=(snap, spoken_dur),
                                daemon=True,
                                name="duplex-interject-check",
                            ).start()

                if not spoke and start_timeout is not None and start_timeout > 0 and (now - start > start_timeout):
                    break
                if spoke and speak_start is not None and (now - speak_start > max_seconds):
                    break
        finally:
            with self._lock:
                if self._mode == "listening":
                    self._mode = "idle"

        audio = (np.concatenate(frames) if frames else np.zeros(0, dtype="<i2")).astype(np.float32) / 32768.0
        stats = {
            "spoke": spoke,
            "seconds": round(len(audio) / RATE, 2),
            "noise_floor": round(ambient, 1),
            "aec": self.aec_active,
            "from_barge_in": bool(seed_frames),
            "interjected": interjected,
            "interject_text": interject_text,
            "peak": round(float(np.max(np.abs(audio))) if audio.size else 0.0, 3),
        }
        return audio, stats
