"""On-demand local Qwen2.5-Omni-3B manager (llama.cpp CUDA/Vulkan server).

Stores weights and binaries exclusively under `~/.local/share/jarvis-rk-800/`
so repositories and AppImages stay tiny and free of large weights/PII.

Features:
- Fits comfortably in 6 GB VRAM (Q4_K_M 1.96 GB + mmproj-Q8_0 1.43 GB ≈ 3.4 GB on disk)
- Native Arabic & English text, image (`image_url`), AND audio (`input_audio` WAV) input
- Strictly on-demand: `stop()` terminates `llama-server` and frees 100% of GPU VRAM
"""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .. import paths

DEFAULT_PORT = 11435
DEFAULT_HOST = "127.0.0.1"
DEFAULT_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"

MODEL_DIR = paths.DATA_DIR / "models" / "qwen2.5-omni-3b"
MODEL_FILE = MODEL_DIR / "Qwen2.5-Omni-3B-Q4_K_M.gguf"
MMPROJ_FILE = MODEL_DIR / "mmproj-Qwen2.5-Omni-3B-Q8_0.gguf"
BIN_DIR = paths.DATA_DIR / "llama-omni"
PID_FILE = paths.STATE_DIR / "omni_server.pid"
LOG_FILE = paths.STATE_DIR / "omni_server.log"

_LOCK = threading.Lock()
_LAST_ERROR = ""


def find_server_bin() -> Path | None:
    if not BIN_DIR.is_dir():
        return None
    direct = BIN_DIR / "llama-server"
    if direct.is_file():
        return direct
    for cand in sorted(BIN_DIR.rglob("llama-server")):
        if cand.is_file():
            return cand
    return None


def _compute_ld_path(srv: Path) -> str:
    dirs: list[str] = [str(srv.parent)]
    ld_cache = BIN_DIR / ".ldpath"
    if ld_cache.is_file():
        raw = ld_cache.read_text(encoding="utf-8", errors="ignore").strip()
        for p in raw.split(":"):
            if p and p not in dirs and Path(p).is_dir():
                dirs.append(p)
    for so_dir in sorted({str(p.parent) for p in BIN_DIR.rglob("*.so*")}):
        if so_dir not in dirs:
            dirs.append(so_dir)
    prev = os.environ.get("LD_LIBRARY_PATH") or ""
    if prev:
        dirs.append(prev)
    return ":".join(dirs)


def is_installed() -> bool:
    return (
        MODEL_FILE.is_file()
        and MODEL_FILE.stat().st_size > 1_000_000_000
        and MMPROJ_FILE.is_file()
        and MMPROJ_FILE.stat().st_size > 500_000_000
        and find_server_bin() is not None
    )


def _read_pid() -> int | None:
    if not PID_FILE.is_file():
        return None
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return pid
    except Exception:
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def is_running(url: str = DEFAULT_URL, timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def status(url: str = DEFAULT_URL) -> dict[str, Any]:
    total_bytes = 0
    for f in (MODEL_FILE, MMPROJ_FILE):
        if f.is_file():
            try:
                total_bytes += f.stat().st_size
            except OSError:
                pass
    running = is_running(url)
    return {
        "installed": is_installed(),
        "running": running,
        "url": url,
        "model": "Qwen2.5-Omni-3B (Q4_K_M + mmproj-Q8_0)",
        "model_gb": round(total_bytes / (1024 ** 3), 2),
        "server_bin": str(find_server_bin() or ""),
        "pid": _read_pid(),
        "error": _LAST_ERROR,
    }


def start(
    *,
    port: int = DEFAULT_PORT,
    gpu_layers: int = 99,
    num_ctx: int = 4096,
    wait_ready: bool = True,
    timeout_s: float = 90.0,
) -> tuple[bool, str]:
    global _LAST_ERROR
    url = f"http://{DEFAULT_HOST}:{port}"
    with _LOCK:
        if is_running(url):
            _LAST_ERROR = ""
            return True, f"Omni 3B already running on {url}"

        srv = find_server_bin()
        if srv is None:
            _LAST_ERROR = "llama-server binary not found in ~/.local/share/jarvis-rk-800/llama-omni"
            return False, _LAST_ERROR
        if not MODEL_FILE.is_file() or not MMPROJ_FILE.is_file():
            _LAST_ERROR = "Qwen2.5-Omni-3B GGUF weights not found"
            return False, _LAST_ERROR

        paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(srv),
            "--host", DEFAULT_HOST,
            "--port", str(port),
            "-m", str(MODEL_FILE),
            "--mmproj", str(MMPROJ_FILE),
            "-ngl", str(gpu_layers),
            "-c", str(num_ctx),
            "--parallel", "1",
            "--flash-attn", "auto",
            "--no-ui",
        ]
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = _compute_ld_path(srv)

        try:
            log_fh = open(LOG_FILE, "ab")
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
                cwd=str(srv.parent),
            )
            PID_FILE.write_text(str(proc.pid), encoding="utf-8")
        except Exception as exc:
            _LAST_ERROR = f"Failed to launch llama-server: {exc}"
            return False, _LAST_ERROR

    if not wait_ready:
        return True, f"Starting Omni 3B (pid {proc.pid})…"

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = ""
            try:
                tail = LOG_FILE.read_text(encoding="utf-8", errors="ignore")[-400:]
            except Exception:
                pass
            _LAST_ERROR = f"llama-server exited ({proc.returncode}): {tail.strip()}"
            PID_FILE.unlink(missing_ok=True)
            return False, _LAST_ERROR
        if is_running(url, timeout=0.6):
            _LAST_ERROR = ""
            return True, f"Qwen2.5-Omni-3B ready on {url}"
        time.sleep(0.4)

    _LAST_ERROR = f"Timed out waiting for Omni 3B on {url}"
    return False, _LAST_ERROR


def stop() -> tuple[bool, str]:
    global _LAST_ERROR
    with _LOCK:
        pid = _read_pid()
        if pid is None:
            # Also try cleaning any stray llama-server launched from our BIN_DIR
            try:
                out = subprocess.check_output(["ps", "-eo", "pid,args"], text=True)
                for line in out.splitlines():
                    if "llama-omni" in line and "llama-server" in line:
                        p = int(line.split()[0])
                        try:
                            os.kill(p, signal.SIGTERM)
                        except OSError:
                            pass
            except Exception:
                pass
            return True, "Omni 3B stopped (0 MiB VRAM)"
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.15)
            except OSError:
                break
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                pass
        PID_FILE.unlink(missing_ok=True)
        _LAST_ERROR = ""
        return True, "Omni 3B stopped and VRAM freed"


def chat(
    messages: list[dict[str, Any]],
    *,
    url: str = DEFAULT_URL,
    max_tokens: int = 256,
    temperature: float = 0.3,
    timeout: float = 55.0,
    auto_start: bool = True,
) -> tuple[str, float]:
    """Send OpenAI-compatible text / image_url / input_audio messages to Qwen2.5-Omni-3B."""
    if not is_running(url):
        if not auto_start:
            raise RuntimeError("Qwen2.5-Omni-3B server is not running")
        ok, msg = start()
        if not ok:
            raise RuntimeError(msg)

    t0 = time.perf_counter()
    payload: dict[str, Any] = {
        "model": "qwen2.5-omni-3b",
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt_ms = (time.perf_counter() - t0) * 1000.0
    content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    return content, dt_ms


def ask_audio(
    wav_bytes: bytes,
    *,
    system_prompt: str = (
        "You are Jarvis, a concise bilingual (Arabic & English) voice assistant. "
        "Listen carefully to the user's audio and reply naturally in 1-3 short sentences "
        "in the exact same language they spoke."
    ),
    user_hint: str = "استمع إلى التسجيل الصوتي وأجب عليه مباشرة وبإيجاز بنفس اللغة.",
    url: str = DEFAULT_URL,
    max_tokens: int = 220,
    auto_start: bool = True,
) -> tuple[str, float]:
    """Send raw WAV audio directly to Qwen2.5-Omni-3B (bypasses external STT)."""
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_hint},
                {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
            ],
        },
    ]
    return chat(messages, url=url, max_tokens=max_tokens, auto_start=auto_start)
