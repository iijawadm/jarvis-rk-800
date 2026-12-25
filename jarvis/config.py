"""Configuration: typed defaults, TOML load/save, validation.

The config file is user-facing and human-editable. We write a small TOML
subset (tables of scalars and string lists) so no extra dependency is needed.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import time
import tomllib
from typing import Any

from . import paths

def _default_desktop_engine() -> str:
    """Default to 'tine' when tine is installed, otherwise 'deskdive'."""
    tine_bin = paths.Path.home() / ".local/bin/tine"
    if tine_bin.is_file() or shutil.which("tine"):
        return "tine"
    return "deskdive"


# --------------------------------------------------------------------------
# defaults
# --------------------------------------------------------------------------
DEFAULTS: dict[str, dict[str, Any]] = {
    "app": {
        "user_name": "User",
        "close_hides_window": True,
        "start_minimized": False,
        "orb_enabled": True,
        "language_ui": "en",
        "setup_complete": False,
        "desktop_engine": _default_desktop_engine(),  # tine | deskdive
    },
    "obsidian": {
        "vault_path": "",  # empty -> defaults to ~/Documents/Obsidian Vault
        "brain_folder": "Jarvis Brain",
        "auto_sync": True,
    },
    "decision": {
        "enabled": True,
        "engine": "laya",               # laya | heuristic | off
        "model": "convaiinnovations/laya",
        "subfolder": "multilingual",
        "device": "auto",               # auto | cpu | cuda
        "min_vram_mb": 1800,
        "confidence_threshold": 0.60,
        "risk_threshold": 0.62,
        "prewarm": True,
    },
    "orb": {
        "style": "face",          # face (EMO OLED eyes) | orb (Liquid Glass sphere)
        "size": 132,
        "x": -1,
        "y": -1,
        "fps": 30,
        "opacity": 0.96,
        "palette": "cyan",
        "show_transcript": True,
        "click_through": False,
        "reduced_motion": False,
        "always_on_top": True,
        "always_on_visible_workspace": False,
    },
    "vcursor": {
        "auto_hide_seconds": 300,   # 0 = never hide on idle; default 300 (5 minutes)
    },
    "voice": {
        "languages": ["en", "ar"],
        "default_language": "en",
        "auto_detect": True,
        "speak": True,
        "ack_enabled": True,
        "live_conversation": True,
        "aec_enabled": True,
        "duplex_barge_in": True,
        "duplex_jarvis_interject": True,
        "duplex_barge_in_threshold": 280.0,
        "duplex_interject_sec": 5.5,
        "live_silence_ms": 380,
        "silence_ms": 520,
        "mic_source": "",
        "stt_provider": "groq",
        "stt_groq_model": "whisper-large-v3",
        "stt_model": "small",
        "stt_threads": 6,
        "stt_compute": "int8",
        "listen_timeout": 120.0,
        "voice_en": str(
            paths.Path.home()
            / ".local/share/piper/voices/en_GB-alan-medium/en_GB-alan-medium.onnx"
        ),
        "voice_ar": str(
            paths.Path.home()
            / ".local/share/piper/voices/ar_JO-kareem-low/ar_JO-kareem-low.onnx"
        ),
        "volume": 1.0,
        # TTS provider: "voicebox" (100% free local GPU) | "gemini" | "groq" | "edge" | "fish" | "piper" | "auto"
        "tts_provider": "voicebox",
        "voicebox_url": "http://127.0.0.1:17493",
        "voicebox_voice_en": "Jarvis-George-EN",
        "voicebox_voice_ar": "Gemini-Enceladus-AR",
        "gemini_model": "gemini-3.8-flash-tts",
        "gemini_voice": "Enceladus",
        "groq_voice_en": "troy",
        "groq_voice_ar": "fahad",
        "arabic_tts_enabled": True,
        "edge_voice_en": "en-GB-RyanNeural",
        "edge_voice_ar": "ar-SA-HamedNeural",
        "edge_rate": "+0%",
        "edge_timeout": 8.0,
        "edge_cooldown": 60.0,
        "fish_model": "s2.1-pro-free",
        "fish_voice_en": "14129c3e320149449d6bada6862f7338",
        "fish_voice_ar": "b26519ebdcd14bec967c020c5aabc927",
        "fish_speed": 1.0,
        "fish_sample_rate": 24000,
        "fish_latency": "balanced",
        "fish_timeout": 10.0,
        "fish_cooldown": 120.0,
    },
    "wake": {
        "enabled": True,
        "hey_jarvis": True,
        "ok_jarvis": True,
        "sensitivity": 0.55,
        "push_to_talk": True,
    },
    "brain": {
        "primary": "mimo",          # mimo (OpenCode free pool) | free_llm | local
        "online_enabled": True,
        "opencode_agent": "build",
        "opencode_auto_approve": True,
        "opencode_follow_active": False,
        "opencode_session_id": "",
        "opencode_ephemeral": False,
        "mediator_enabled": True,
        "zero_thinking": True,
        "opencode_free_models": [
            "opencode/nemotron-3.5-lightning-free",
            "opencode/hy4-flash-free",
            "opencode/mimo-v2.6-flash-free",
            "opencode/deepseek-v4.1-flash-free",
            "opencode/flint-40b-free",
            "opencode/beam-free",
        ],
        "mimo_model": "opencode/nemotron-3.5-lightning-free",
        "mimo_timeout": 25.0,
        "mimo_cooldown": 300.0,
        "opencode_session_turns": 50,
        "auto_router_enabled": True,
        "auto_router_model": "free-llm/auto:fast",
        "auto_router_timeout": 25.0,
        "auto_router_cooldown": 300.0,
        "fallback_enabled": True,
        "memory_context_enabled": True,
        "history_turns": 8,
        "max_reply_sentences": 3,
        "image_provider": "auto",   # auto (online -> local) | online | local
        "local_image_model": "stabilityai/sd-turbo",
    },
    "local": {
        "model": "qwen3-vl:4b",
        "url": "http://127.0.0.1:11434",
        "device": "gpu",            # gpu | cpu
        "keep_alive": "168h",
        "num_ctx": 4096,
        "num_thread": 6,
        "max_concurrent": 1,
        "timeout": 60.0,
        "tools_enabled": True,
    },
    "omni": {
        "enabled": False,
        "url": "http://127.0.0.1:11435",
        "port": 11435,
        "gpu_layers": 99,
        "num_ctx": 4096,
        "auto_start": False,
    },
    "privacy": {
        "save_conversations": True,
        "screenshots_to_online": False,
        "screen_on_demand_only": True,
        "log_transcripts": False,
        "save_screenshots": False,
    },
    "safety": {
        "confirm_high_risk": True,
        "confirm_timeout": 30.0,
        "allow_shell": False,
        "shell_allowlist": ["uname", "uptime", "df", "free", "date", "whoami"],
    },
    "integrations": {
        "gmail": False,
        "calendar": False,
        "adb": True,
    },
    "heartbeat": {
        "enabled": True,
        "interval_minutes": 60,
        "telegram_enabled": True,
        "notify_enabled": True,
        "speak_enabled": False,
    },
}

# validation ranges: (section, key) -> (min, max)
_RANGES = {
    ("orb", "size"): (72, 320),
    ("orb", "fps"): (10, 60),
    ("orb", "opacity"): (0.3, 1.0),
    ("vcursor", "auto_hide_seconds"): (0, 3600),
    ("voice", "stt_threads"): (1, 16),
    ("voice", "listen_timeout"): (3.0, 300.0),
    ("voice", "silence_ms"): (250, 3000),
    ("voice", "live_silence_ms"): (250, 1500),
    ("voice", "duplex_barge_in_threshold"): (120.0, 2000.0),
    ("voice", "duplex_interject_sec"): (2.5, 20.0),
    ("voice", "volume"): (0.0, 1.5),
    ("voice", "edge_timeout"): (2.0, 30.0),
    ("voice", "edge_cooldown"): (10.0, 600.0),
    ("voice", "fish_timeout"): (2.0, 30.0),
    ("voice", "fish_cooldown"): (10.0, 600.0),
    ("wake", "sensitivity"): (0.1, 0.95),
    ("brain", "mimo_timeout"): (5.0, 120.0),
    ("brain", "mimo_cooldown"): (30.0, 3600.0),
    ("brain", "auto_router_timeout"): (5.0, 120.0),
    ("brain", "auto_router_cooldown"): (30.0, 3600.0),
    ("brain", "history_turns"): (0, 50),
    ("brain", "max_reply_sentences"): (1, 6),
    ("local", "num_ctx"): (1024, 32768),
    ("local", "num_thread"): (1, 16),
    ("local", "timeout"): (10.0, 300.0),
    ("safety", "confirm_timeout"): (5.0, 300.0),
    ("heartbeat", "interval_minutes"): (5, 1440),
    ("decision", "min_vram_mb"): (512, 16384),
    ("decision", "confidence_threshold"): (0.1, 0.99),
    ("decision", "risk_threshold"): (0.1, 0.99),
}

_ENUMS = {
    ("app", "desktop_engine"): {"tine", "deskdive"},
    ("decision", "engine"): {"laya", "heuristic", "off"},
    ("decision", "device"): {"auto", "cpu", "cuda"},
    ("orb", "palette"): {"teal", "amber", "mono", "cyan"},
    ("brain", "primary"): {"mimo", "free_llm", "local", "omni"},
    ("brain", "image_provider"): {"auto", "online", "local"},
    ("local", "device"): {"gpu", "cpu"},
    ("voice", "tts_provider"): {"voicebox", "gemini", "groq", "edge", "fish", "piper", "auto"},
    ("voice", "stt_provider"): {"groq", "local", "auto"},
    ("voice", "stt_model"): {"base", "small", "medium"},
    ("voice", "stt_compute"): {"int8", "int8_float16", "float16", "float32"},
}


class ConfigError(Exception):
    pass


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _validate(cfg: dict) -> list[str]:
    warnings: list[str] = []
    for (sec, key), (lo, hi) in _RANGES.items():
        val = cfg.get(sec, {}).get(key)
        if isinstance(val, (int, float)):
            if val < lo or val > hi:
                cfg[sec][key] = max(lo, min(hi, val))
                warnings.append(f"{sec}.{key} clamped to {cfg[sec][key]}")
    for (sec, key), allowed in _ENUMS.items():
        val = cfg.get(sec, {}).get(key)
        if val not in allowed:
            cfg[sec][key] = DEFAULTS[sec][key]
            warnings.append(f"{sec}.{key} reset to {cfg[sec][key]}")
    langs = cfg.get("voice", {}).get("languages") or ["en"]
    cfg["voice"]["languages"] = [str(x) for x in langs]
    if cfg["voice"]["default_language"] not in cfg["voice"]["languages"]:
        cfg["voice"]["default_language"] = cfg["voice"]["languages"][0]
        warnings.append("voice.default_language reset to first selected language")
    return warnings


# --------------------------------------------------------------------------
# TOML writer (subset)
# --------------------------------------------------------------------------
def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_fmt(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def dumps(cfg: dict) -> str:
    lines = [
        "# Jarvis RK 800 configuration",
        "# Edit freely, or use the Settings window. Changes apply on restart.",
        "",
    ]
    for section, values in cfg.items():
        lines.append(f"[{section}]")
        for key, val in values.items():
            lines.append(f"{key} = {_fmt(val)}")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# load / save
# --------------------------------------------------------------------------
def load() -> tuple[dict, list[str]]:
    paths.ensure_dirs()
    cfg = copy.deepcopy(DEFAULTS)
    warnings: list[str] = []
    if paths.CONFIG_FILE.exists():
        try:
            with open(paths.CONFIG_FILE, "rb") as fh:
                user = tomllib.load(fh)
            cfg = _merge(cfg, user)
        except Exception as exc:  # malformed TOML must never brick the app
            warnings.append(f"config.toml unreadable ({exc}); using defaults")
            _backup_broken()
    warnings.extend(_validate(cfg))
    return cfg, warnings


def _backup_broken() -> None:
    try:
        ts = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(paths.CONFIG_FILE, paths.CONFIG_FILE.with_suffix(f".broken-{ts}"))
    except Exception:
        pass


def save(cfg: dict) -> None:
    paths.ensure_dirs()
    if paths.CONFIG_FILE.exists():
        try:
            shutil.copy2(paths.CONFIG_FILE, paths.CONFIG_FILE.with_suffix(".bak"))
        except Exception:
            pass
    tmp = paths.CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(dumps(cfg), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(paths.CONFIG_FILE)


def set_value(cfg: dict, dotted: str, raw: str) -> tuple[dict, str]:
    """Set cfg[section][key] from a CLI string, coercing to the default type."""
    if "." not in dotted:
        raise ConfigError("expected section.key")
    sec, key = dotted.split(".", 1)
    if sec not in DEFAULTS:
        raise ConfigError(f"unknown section: {sec}")
    if key not in DEFAULTS[sec]:
        raise ConfigError(f"unknown key: {dotted}")
    cur = DEFAULTS[sec][key]
    if isinstance(cur, bool):
        val: Any = raw.strip().lower() in ("1", "true", "yes", "on")
    elif isinstance(cur, int):
        val = int(raw)
    elif isinstance(cur, float):
        val = float(raw)
    elif isinstance(cur, list):
        val = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        val = raw
    cfg[sec][key] = val
    warns = _validate(cfg)
    return cfg, "; ".join(warns)


def write_default_if_missing() -> bool:
    paths.ensure_dirs()
    if paths.CONFIG_FILE.exists():
        return False
    save(copy.deepcopy(DEFAULTS))
    return True
