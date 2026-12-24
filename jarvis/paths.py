"""XDG-aware paths for Jarvis RK 800.

Everything lives under the user's home; nothing requires root.
"""
from __future__ import annotations

import os
from pathlib import Path

APP_ID = "jarvis-rk-800"
APP_NAME = "Jarvis RK 800"


def _xdg(env: str, default: str) -> Path:
    base = os.environ.get(env) or os.path.expanduser(default)
    return Path(base)


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", "~/.config") / APP_ID
DATA_DIR = _xdg("XDG_DATA_HOME", "~/.local/share") / APP_ID
STATE_DIR = _xdg("XDG_STATE_HOME", "~/.local/state") / APP_ID
CACHE_DIR = _xdg("XDG_CACHE_HOME", "~/.cache") / APP_ID

CONFIG_FILE = CONFIG_DIR / "config.toml"
WIZARD_FILE = DATA_DIR / "wizard.json"
MEMORY_FILE = DATA_DIR / "memory.md"
SOUL_FILE = DATA_DIR / "soul.md"
FACTS_FILE = DATA_DIR / "facts.json"
ACK_DIR = DATA_DIR / "acks"
ORB_POS_FILE = STATE_DIR / "orb_pos.json"
ACTION_LOG = STATE_DIR / "actions.jsonl"
ENGINE_LOG = STATE_DIR / "engine.log"
ORB_LOG = STATE_DIR / "orb.log"
SHOT_DIR = STATE_DIR / "shots"

PROJECT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = PROJECT_DIR / "assets"


def runtime_dir() -> Path:
    """Private runtime dir for the control socket (0700)."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    d = Path(base) / APP_ID
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def socket_path() -> Path:
    return runtime_dir() / "engine.sock"


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, DATA_DIR, STATE_DIR, CACHE_DIR, ACK_DIR, SHOT_DIR):
        d.mkdir(parents=True, exist_ok=True)
