"""Desktop control engines management for Jarvis RK 800 (Tine & DeskDive).

Provides:
- `get_engines_status(cfg=None) -> dict`: real runtime checks for Tine and DeskDive.
- `get_active_engine(cfg=None) -> str`: current configured engine ("tine" | "deskdive").
- `set_active_engine(engine, cfg=None) -> dict`: updates Jarvis config AND syncs
  `~/.config/opencode/opencode.json` (`agent.jarvis` and `agents.jarvis`).
- `install_engine(engine, progress_cb=None) -> dict`: installs or repairs "tine",
  "deskdive", or "both" with incremental progress reporting.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .. import config as rkconfig

VALID_ENGINES = ("tine", "deskdive")

HOME = Path.home()
LOCAL_BIN = HOME / ".local/bin"

# Tine paths
TINE_BIN = LOCAL_BIN / "tine"
TINE_VENV = HOME / ".local/share/tine-venv"
TINE_SCRATCH_SRC = HOME / ".gemini/antigravity/scratch/tine"
TINE_FALLBACK_SRC = HOME / ".local/share/tine-src"
TINE_REPO_URL = "https://github.com/smythp/tine.git"
GNOME_EXT_DIR = HOME / ".local/share/gnome-shell/extensions"
OCR_EXT_UUID = "ocr-screenshot@local"
WINRECTS_EXT_UUID = "winrects@cua"
OCR_EXT_DST = GNOME_EXT_DIR / OCR_EXT_UUID
WINRECTS_EXT_DST = GNOME_EXT_DIR / WINRECTS_EXT_UUID

# DeskDive paths
DESKDIVE_BIN = LOCAL_BIN / "deskdive"
DESKDIVE_SHARE_DIR = HOME / ".local/share/deskdive"
DESKDIVE_BRIDGE = DESKDIVE_SHARE_DIR / "gnome_wayland_bridge.py"
DESKDIVE_CFG_DIR = HOME / ".config/deskdive"
DESKDIVE_CFG = DESKDIVE_CFG_DIR / "deskdive.toml"
DESKDIVE_SCRATCH_SRC = HOME / ".gemini/antigravity/scratch/DeskDive"
DESKDIVE_FALLBACK_SRC = HOME / ".local/share/deskdive-src"
DESKDIVE_REPO_URL = "https://github.com/lymvista/DeskDive.git"

# OpenCode config path
OPENCODE_CFG = HOME / ".config/opencode/opencode.json"

_OPENCODE_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# OpenCode Jarvis agent definitions (synced cleanly on engine switch)
# ---------------------------------------------------------------------------
_TINE_DESCRIPTION = (
    "Jarvis Visual Desktop Agent — Tine (zero-popup GNOME Wayland + glowing visual AI cursor, AT-SPI2 + uinput)"
)
_TINE_PROMPT = (
    "You are JARVIS, the user's visual desktop & coding agent inside OpenCode on Linux GNOME Wayland.\n\n"
    "## SYSTEM-1 DECISION ENGINE: LAYA (BEFORE ACTING)\n"
    "- For ambiguous, bilingual, or potentially risky desktop/system tasks, call `jarvis-desktop` MCP tool "
    "`desktop_laya_decide(text)` first to get calibrated `route`, `brain_tier`, `risk_prob`, and `needs_confirm`. "
    "If `needs_confirm` is true, ask the user before executing.\n\n"
    "## PRIMARY VISUAL DESKTOP ENGINE: TINE (ZERO-POPUP GNOME WAYLAND + GLOWING VISUAL CURSOR)\n"
    "- For ALL app switching, browser navigation, clicking, typing, and desktop actions, use the `tine` CLI via `bash` "
    "(installed at `~/.local/bin/tine`, persistent input daemon running, NO GNOME Share Screen popups, glowing cyan visual "
    "AI cursor + click pulse automatically shown on screen for every move & click!).\n"
    "- NEVER use `browse`, `playwright`, `webfetch`, or `flatpak run ... <url>` shortcuts when asked to act visually.\n"
    "- Standard Tine workflow:\n"
    "  1. Observe the desktop: `tine windows` (list open windows) and `tine describe` (full screenshot + AT-SPI2 tree with "
    "`ref_1`, `ref_2`, ...), or `tine screenshot -o /tmp/tine_view.png --grid` (adds labeled `A1`..`E3` grid) and inspect "
    "the PNG with the `read` tool if you need visual coordinates.\n"
    "  2. Focus a window cleanly without clicking blindly: `tine focus Vivaldi` (or any window title substring).\n"
    "  3. Click visually (shows the glowing cyan AI cursor + animated click pulse right where it clicks!):\n"
    "     - By AT-SPI2 ref: `tine click ref_3`\n"
    "     - By grid cell: `tine click B3`\n"
    "     - By exact physical pixel coordinates: `tine click 960,540`\n"
    "     - Or non-pointer AT-SPI2 invoke: `tine activate ref_3`\n"
    "  4. Type & press keys:\n"
    "     - Focus address bar: `tine key ctrl+l`\n"
    "     - Type text: `tine type \"youtube.com\"`\n"
    "     - Press Enter: `tine key Return`\n"
    "     - Scroll or navigate: `tine key Page_Down` / `tine key space`\n"
    "  5. CRITICAL SEARCH-BEFORE-CLICK RULE: NEVER click random videos on the YouTube homepage! Before clicking any video, "
    "verify that the creator or topic the user asked for is VISIBLY shown in the screenshot/tree. If not, "
    "FIRST click the YouTube search bar (or press `/` on YouTube), type the exact query, press `Return`, take a fresh "
    "`tine screenshot -o /tmp/tine_results.png --grid`, read it, and ONLY THEN click the matching video!\n"
    "  6. If `tine` ever fails for any reason, `deskdive` MCP (`desktop_observe` -> `desktop_act`) remains available as a secondary backup.\n"
    "- Reply concisely in the user's language (Arabic or English) reporting only what you actually executed and verified on screen."
)

_DESKDIVE_DESCRIPTION = (
    "Jarvis Visual Desktop Agent — DeskDive (MCP GNOME Wayland ScreenCast + /dev/uinput)"
)
_DESKDIVE_PROMPT = (
    "You are JARVIS, the user's visual desktop & coding agent inside OpenCode on Linux GNOME Wayland.\n\n"
    "## SYSTEM-1 DECISION ENGINE: LAYA (BEFORE ACTING)\n"
    "- For ambiguous, bilingual, or potentially risky desktop/system tasks, call `jarvis-desktop` MCP tool "
    "`desktop_laya_decide(text)` first to get calibrated `route`, `brain_tier`, `risk_prob`, and `needs_confirm`. "
    "If `needs_confirm` is true, ask the user before executing.\n\n"
    "## PRIMARY VISUAL DESKTOP ENGINE: DESKDIVE (MCP SCREENCAST + /DEV/UINPUT)\n"
    "- For ALL app switching, browser navigation, clicking, typing, and desktop actions, use the `deskdive` MCP tools "
    "(`desktop_observe` to capture the live Wayland screen and active window envelope, followed by `desktop_act` with "
    "incremented `envelope.seq` for `click`, `text`, `key`, `scroll`, and `move`).\n"
    "- NEVER use `browse`, `playwright`, `webfetch`, or `flatpak run ... <url>` shortcuts when asked to act visually.\n"
    "- Standard DeskDive workflow:\n"
    "  1. Call `desktop_observe` to see the live desktop and obtain the latest `envelope`.\n"
    "  2. Increment `envelope.seq` by 1 and set a unique `command_id` on each `desktop_act` call.\n"
    "  3. Click visually using normalized coordinates `[0..1]` (`{\"click\":{\"target\":{\"point\":{\"x\":0.5,\"y\":0.5}},\"button\":\"left\",\"count\":1}}`).\n"
    "  4. Type text with `{\"text\":\"...\"}` and press keys with `{\"key\":{\"chord\":[\"Return\"]}}` or `[\"Control_L\",\"l\"]`.\n"
    "  5. CRITICAL SEARCH-BEFORE-CLICK RULE: NEVER click random videos on the YouTube homepage! Before clicking any video, "
    "verify that the creator or topic the user asked for is VISIBLY shown in the observed screenshot. If not, FIRST click the "
    "YouTube search bar, type the exact query, press `Return`, observe the updated results, and ONLY THEN click the matching video!\n"
    "  6. If `deskdive` ever fails or is blocked by a portal prompt, `tine` CLI (`tine windows`, `tine screenshot --grid`, "
    "`tine focus`, `tine click`, `tine type`, `tine key`) remains available via `bash` as a secondary backup.\n"
    "- Reply concisely in the user's language (Arabic or English) reporting only what you actually executed and verified on screen."
)

_DEFAULT_DESKDIVE_TOML = """# DeskDive configuration (managed by Jarvis RK 800)

[routing]
speech = "disabled"
brain = "free_vision"
motor = "direct"
verify = "os"

[profiles.free_vision]
adapter = "openai-compat"
model = "google-ai-studio/gemini-2.5-flash"
endpoint = "http://127.0.0.1:4000/v1"
thinking = false
api_key_env = "FREE_LLM_API_KEY"

[profiles.free_fast]
adapter = "openai-compat"
model = "auto:fast"
endpoint = "http://127.0.0.1:4000/v1"
thinking = false
api_key_env = "FREE_LLM_API_KEY"

[profiles.ollama_vl]
adapter = "ollama"
model = "qwen3-vl:4b"
endpoint = "http://127.0.0.1:11434"
thinking = false
"""


# ---------------------------------------------------------------------------
# Environment & probe helpers
# ---------------------------------------------------------------------------
def _desktop_env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    env.setdefault("DISPLAY", ":0")
    local_bin = str(LOCAL_BIN)
    cur_path = env.get("PATH", "")
    if local_bin not in cur_path.split(":"):
        env["PATH"] = f"{local_bin}:{cur_path}" if cur_path else local_bin
    return env


def _resolve_tine_bin() -> Path | None:
    if TINE_BIN.is_file() or (TINE_BIN.is_symlink() and TINE_BIN.exists()):
        return TINE_BIN
    found = shutil.which("tine")
    return Path(found) if found else None


def _resolve_deskdive_bin() -> Path | None:
    if DESKDIVE_BIN.is_file() or (DESKDIVE_BIN.is_symlink() and DESKDIVE_BIN.exists()):
        return DESKDIVE_BIN
    found = shutil.which("deskdive")
    return Path(found) if found else None


def _enabled_gnome_extensions() -> set[str]:
    if not shutil.which("gnome-extensions"):
        return set()
    try:
        p = subprocess.run(
            ["gnome-extensions", "list", "--enabled"],
            capture_output=True,
            text=True,
            timeout=2.5,
            env=_desktop_env(),
        )
        if p.returncode == 0:
            return {line.strip() for line in p.stdout.splitlines() if line.strip()}
    except Exception:
        pass
    return set()


def _check_tine_inputd(tine_bin: Path | None) -> bool:
    if tine_bin is None:
        return False
    try:
        p = subprocess.run(
            [str(tine_bin), "inputd", "status"],
            capture_output=True,
            text=True,
            timeout=2.5,
            env=_desktop_env(),
        )
        out = f"{p.stdout}\n{p.stderr}".lower()
        if "not running" in out:
            return False
        return p.returncode == 0 and ("running" in out or "pid" in out)
    except Exception:
        return False


def ensure_tine_inputd(timeout: float = 4.0) -> bool:
    """Start tine's persistent input daemon if installed and not already running."""
    tine_bin = _resolve_tine_bin()
    if tine_bin is None:
        return False
    if _check_tine_inputd(tine_bin):
        return True
    try:
        subprocess.run(
            [str(tine_bin), "inputd", "start"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_desktop_env(),
        )
    except Exception:
        return False
    return _check_tine_inputd(tine_bin)


def _uinput_accessible() -> bool:
    return os.path.exists("/dev/uinput") and os.access("/dev/uinput", os.R_OK | os.W_OK)


def get_active_engine(cfg: dict | None = None) -> str:
    """Return configured desktop engine ('tine' or 'deskdive')."""
    if cfg is None:
        try:
            cfg, _ = rkconfig.load()
        except Exception:
            cfg = {}
    val = str((cfg.get("app") or {}).get("desktop_engine") or "").strip().lower()
    if val in VALID_ENGINES:
        return val
    return "tine" if _resolve_tine_bin() is not None else "deskdive"


# ---------------------------------------------------------------------------
# Status inspection
# ---------------------------------------------------------------------------
def get_engines_status(cfg: dict | None = None) -> dict[str, Any]:
    """Inspect real availability & runtime details for BOTH Tine and DeskDive."""
    active = get_active_engine(cfg)
    uinput_ok = _uinput_accessible()
    enabled_exts = _enabled_gnome_extensions()

    # --- Tine ---
    tine_bin = _resolve_tine_bin()
    tine_bin_exists = tine_bin is not None
    tine_venv_exists = (TINE_VENV / "bin/tine").is_file() or (TINE_VENV / "bin/python").is_file()
    inputd_running = _check_tine_inputd(tine_bin)
    ocr_installed = OCR_EXT_DST.is_dir()
    ocr_enabled = OCR_EXT_UUID in enabled_exts
    winrects_installed = WINRECTS_EXT_DST.is_dir()
    winrects_enabled = WINRECTS_EXT_UUID in enabled_exts
    tine_src = ""
    if (TINE_SCRATCH_SRC / "pyproject.toml").is_file():
        tine_src = str(TINE_SCRATCH_SRC)
    elif (TINE_FALLBACK_SRC / "pyproject.toml").is_file():
        tine_src = str(TINE_FALLBACK_SRC)

    tine_installed = tine_bin_exists and (tine_venv_exists or tine_bin.is_file())
    tine_ready = tine_installed and (ocr_installed or winrects_installed or uinput_ok)

    if not tine_installed:
        tine_summary = "Not installed"
    else:
        parts = ["Wayland"]
        if winrects_enabled or winrects_installed:
            parts.append("Visual Cursor")
        if inputd_running:
            parts.append("inputd active")
        elif not uinput_ok:
            parts.append("no /dev/uinput")
        tine_summary = " + ".join(parts[:2]) + (f" · {parts[2]}" if len(parts) > 2 else "")

    tine_info = {
        "id": "tine",
        "name": "Tine",
        "installed": tine_installed,
        "ready": tine_ready,
        "summary": tine_summary,
        "binary": str(tine_bin or TINE_BIN),
        "binary_exists": tine_bin_exists,
        "venv_exists": tine_venv_exists,
        "inputd_running": inputd_running,
        "uinput_accessible": uinput_ok,
        "ocr_extension_installed": ocr_installed,
        "ocr_extension_enabled": ocr_enabled,
        "winrects_extension_installed": winrects_installed,
        "winrects_extension_enabled": winrects_enabled,
        "source_dir": tine_src,
    }

    # --- DeskDive ---
    dd_bin = _resolve_deskdive_bin()
    dd_bin_exists = dd_bin is not None
    dd_bridge_exists = DESKDIVE_BRIDGE.is_file()
    dd_cfg_exists = DESKDIVE_CFG.is_file()
    dd_src = ""
    if (DESKDIVE_SCRATCH_SRC / "Cargo.toml").is_file():
        dd_src = str(DESKDIVE_SCRATCH_SRC)
    elif (DESKDIVE_FALLBACK_SRC / "Cargo.toml").is_file():
        dd_src = str(DESKDIVE_FALLBACK_SRC)

    dd_installed = dd_bin_exists
    dd_ready = dd_bin_exists and dd_bridge_exists and dd_cfg_exists

    if not dd_installed:
        dd_summary = "Not installed"
    elif not dd_bridge_exists:
        dd_summary = "Wayland bridge missing"
    elif not dd_cfg_exists:
        dd_summary = "Config missing"
    else:
        dd_summary = "MCP ScreenCast + uinput" if uinput_ok else "MCP ScreenCast (no /dev/uinput)"

    deskdive_info = {
        "id": "deskdive",
        "name": "DeskDive",
        "installed": dd_installed,
        "ready": dd_ready,
        "summary": dd_summary,
        "binary": str(dd_bin or DESKDIVE_BIN),
        "binary_exists": dd_bin_exists,
        "bridge_exists": dd_bridge_exists,
        "config_exists": dd_cfg_exists,
        "uinput_accessible": uinput_ok,
        "source_dir": dd_src,
    }

    return {
        "ok": True,
        "active_engine": active,
        "tine": tine_info,
        "deskdive": deskdive_info,
    }


# ---------------------------------------------------------------------------
# Switch engine + sync OpenCode agent.jarvis / agents.jarvis
# ---------------------------------------------------------------------------
def _sync_opencode_jarvis_agent(engine: str) -> tuple[bool, str]:
    """Update agent.jarvis and agents.jarvis in ~/.config/opencode/opencode.json cleanly."""
    if not OPENCODE_CFG.is_file():
        return False, "opencode.json not found"

    desc = _TINE_DESCRIPTION if engine == "tine" else _DESKDIVE_DESCRIPTION
    prompt = _TINE_PROMPT if engine == "tine" else _DESKDIVE_PROMPT

    with _OPENCODE_LOCK:
        try:
            orig_mode = stat.S_IMODE(OPENCODE_CFG.stat().st_mode)
            raw_text = OPENCODE_CFG.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                return False, "opencode.json root is not an object"

            updated = False
            for section in ("agent", "agents"):
                bucket = data.get(section)
                if isinstance(bucket, dict):
                    jarvis_cfg = bucket.get("jarvis")
                    if not isinstance(jarvis_cfg, dict):
                        jarvis_cfg = {"mode": "primary"}
                        bucket["jarvis"] = jarvis_cfg
                    jarvis_cfg["description"] = desc
                    jarvis_cfg["prompt"] = prompt
                    updated = True

            if not updated:
                data["agent"] = {
                    "jarvis": {
                        "description": desc,
                        "mode": "primary",
                        "prompt": prompt,
                    }
                }

            tmp = OPENCODE_CFG.with_suffix(".json.jarvis-tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.chmod(tmp, orig_mode)
            os.replace(tmp, OPENCODE_CFG)
            return True, ""
        except Exception as exc:
            return False, f"OpenCode sync failed: {type(exc).__name__}"


def set_active_engine(engine: str, cfg: dict | None = None) -> dict[str, Any]:
    """Switch active desktop engine in Jarvis config and sync OpenCode Jarvis agent."""
    eng = str(engine or "").strip().lower()
    if eng not in VALID_ENGINES:
        return {
            "ok": False,
            "engine": get_active_engine(cfg),
            "opencode_synced": False,
            "message": "",
            "error": f"Invalid desktop engine '{engine}'. Expected 'tine' or 'deskdive'.",
        }

    loaded_cfg = cfg if cfg is not None else rkconfig.load()[0]
    loaded_cfg.setdefault("app", {})["desktop_engine"] = eng
    rkconfig.save(loaded_cfg)

    oc_ok, oc_err = _sync_opencode_jarvis_agent(eng)

    # Best-effort warm up tine inputd when switching to tine
    if eng == "tine" and _resolve_tine_bin() is not None:
        threading.Thread(target=ensure_tine_inputd, daemon=True, name="tine-inputd-warm").start()

    label = "Tine" if eng == "tine" else "DeskDive"
    if oc_ok:
        msg = f"Switched desktop engine to {label} (synced OpenCode Jarvis agent)."
    else:
        msg = f"Switched desktop engine to {label}."
    return {
        "ok": True,
        "engine": eng,
        "opencode_synced": oc_ok,
        "message": msg,
        "error": oc_err if not oc_ok else "",
    }


# ---------------------------------------------------------------------------
# Installer / Repairer (Tine, DeskDive, Both)
# ---------------------------------------------------------------------------
def _run_cmd(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 300.0,
) -> tuple[bool, str]:
    try:
        p = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_desktop_env(),
        )
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        tail = (err or out).splitlines()[-1] if (err or out) else ""
        return p.returncode == 0, tail[:240]
    except subprocess.TimeoutExpired:
        return False, f"Timed out running {' '.join(argv[:3])}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _emit_progress(
    cb: Callable[..., Any] | None,
    step: str,
    percent: int,
    log: list[str],
) -> None:
    log.append(step)
    if cb is None:
        return
    try:
        cb(step, int(max(0, min(100, percent))))
    except TypeError:
        try:
            cb(step)
        except Exception:
            pass
    except Exception:
        pass


def _install_tine(
    progress_cb: Callable[..., Any] | None,
    log: list[str],
    base_pct: int = 0,
    span_pct: int = 100,
) -> tuple[bool, str]:
    def pct(frac: float) -> int:
        return base_pct + int(round(span_pct * frac))

    _emit_progress(progress_cb, "Checking Tine source repository…", pct(0.05), log)
    src_dir: Path | None = None
    if (TINE_SCRATCH_SRC / "pyproject.toml").is_file():
        src_dir = TINE_SCRATCH_SRC
        _emit_progress(progress_cb, f"Using local Tine source ({src_dir.name})", pct(0.15), log)
    elif (TINE_FALLBACK_SRC / "pyproject.toml").is_file():
        src_dir = TINE_FALLBACK_SRC
        _emit_progress(progress_cb, f"Using Tine source ({src_dir})", pct(0.15), log)
    else:
        _emit_progress(progress_cb, "Cloning smythp/tine repository…", pct(0.12), log)
        TINE_FALLBACK_SRC.parent.mkdir(parents=True, exist_ok=True)
        ok, detail = _run_cmd(
            ["git", "clone", "--depth", "1", TINE_REPO_URL, str(TINE_FALLBACK_SRC)],
            timeout=120.0,
        )
        if not ok:
            return False, f"Failed to clone Tine: {detail}"
        src_dir = TINE_FALLBACK_SRC

    py_sys = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else (shutil.which("python3") or "python3")
    if not (TINE_VENV / "bin/python").is_file():
        _emit_progress(progress_cb, "Creating Tine Python virtual environment…", pct(0.30), log)
        TINE_VENV.parent.mkdir(parents=True, exist_ok=True)
        ok, detail = _run_cmd(
            [py_sys, "-m", "venv", "--system-site-packages", str(TINE_VENV)],
            timeout=90.0,
        )
        if not ok:
            return False, f"Failed to create Tine venv: {detail}"
    else:
        _emit_progress(progress_cb, "Verified Tine virtual environment", pct(0.30), log)

    pip_bin = TINE_VENV / "bin/pip"
    _emit_progress(progress_cb, "Installing Tine package into venv…", pct(0.50), log)
    ok, detail = _run_cmd(
        [str(pip_bin), "install", "--no-build-isolation", "--no-deps", "-e", str(src_dir)],
        timeout=180.0,
    )
    if not ok:
        ok, detail = _run_cmd(
            [str(pip_bin), "install", "-e", str(src_dir)],
            timeout=240.0,
        )
    if not ok:
        return False, f"Failed to pip install Tine: {detail}"

    _emit_progress(progress_cb, "Linking ~/.local/bin/tine…", pct(0.72), log)
    venv_tine = TINE_VENV / "bin/tine"
    if not venv_tine.is_file():
        return False, f"Tine executable missing in venv at {venv_tine}"
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)
    try:
        if TINE_BIN.is_symlink() or TINE_BIN.exists():
            TINE_BIN.unlink()
        TINE_BIN.symlink_to(venv_tine)
    except Exception as exc:
        return False, f"Failed to symlink {TINE_BIN}: {exc}"

    ext_src = src_dir / "extension" / OCR_EXT_UUID
    if ext_src.is_dir():
        _emit_progress(progress_cb, "Installing GNOME extension ocr-screenshot@local…", pct(0.84), log)
        try:
            GNOME_EXT_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copytree(ext_src, OCR_EXT_DST, dirs_exist_ok=True)
            if shutil.which("gnome-extensions"):
                _run_cmd(["gnome-extensions", "enable", OCR_EXT_UUID], timeout=5.0)
        except Exception as exc:
            log.append(f"Warning: extension copy issue ({exc})")

    _emit_progress(progress_cb, "Starting Tine persistent input daemon (inputd)…", pct(0.94), log)
    started = ensure_tine_inputd(timeout=6.0)
    if started:
        _emit_progress(progress_cb, "Tine installed and inputd running", pct(1.0), log)
        return True, "Tine installed and inputd running."
    _emit_progress(progress_cb, "Tine installed (inputd idle)", pct(1.0), log)
    return True, "Tine installed (inputd will start on demand)."


def _install_deskdive(
    progress_cb: Callable[..., Any] | None,
    log: list[str],
    base_pct: int = 0,
    span_pct: int = 100,
) -> tuple[bool, str]:
    def pct(frac: float) -> int:
        return base_pct + int(round(span_pct * frac))

    _emit_progress(progress_cb, "Checking DeskDive binary & source…", pct(0.08), log)
    src_dir: Path | None = None
    if (DESKDIVE_SCRATCH_SRC / "Cargo.toml").is_file():
        src_dir = DESKDIVE_SCRATCH_SRC
    elif (DESKDIVE_FALLBACK_SRC / "Cargo.toml").is_file():
        src_dir = DESKDIVE_FALLBACK_SRC

    need_binary = not DESKDIVE_BIN.is_file()
    if not need_binary:
        ok_ver, ver_out = _run_cmd([str(DESKDIVE_BIN), "--version"], timeout=5.0)
        if ok_ver:
            _emit_progress(progress_cb, f"Verified DeskDive binary ({ver_out or 'ok'})", pct(0.45), log)
        else:
            need_binary = True

    if need_binary:
        if src_dir is None:
            _emit_progress(progress_cb, "Cloning DeskDive repository…", pct(0.18), log)
            DESKDIVE_FALLBACK_SRC.parent.mkdir(parents=True, exist_ok=True)
            ok, detail = _run_cmd(
                ["git", "clone", "--depth", "1", DESKDIVE_REPO_URL, str(DESKDIVE_FALLBACK_SRC)],
                timeout=120.0,
            )
            if not ok:
                return False, f"Failed to clone DeskDive: {detail}"
            src_dir = DESKDIVE_FALLBACK_SRC

        release_bin = src_dir / "target/release/deskdive"
        if not release_bin.is_file():
            cargo = shutil.which("cargo") or str(HOME / ".cargo/bin/cargo")
            if not os.path.isfile(cargo):
                return False, "DeskDive binary missing and Rust cargo is not installed."
            _emit_progress(progress_cb, "Building DeskDive release binary (cargo)…", pct(0.35), log)
            ok, detail = _run_cmd([cargo, "build", "--release"], cwd=src_dir, timeout=600.0)
            if not ok:
                return False, f"DeskDive cargo build failed: {detail}"

        if not release_bin.is_file():
            return False, f"Built DeskDive binary not found at {release_bin}"
        _emit_progress(progress_cb, "Installing ~/.local/bin/deskdive…", pct(0.62), log)
        LOCAL_BIN.mkdir(parents=True, exist_ok=True)
        shutil.copy2(release_bin, DESKDIVE_BIN)
        os.chmod(DESKDIVE_BIN, 0o755)

    _emit_progress(progress_cb, "Deploying fast GNOME Wayland bridge…", pct(0.76), log)
    bundled_bridge = Path(__file__).resolve().with_name("deskdive_wayland_bridge.py")
    candidates: list[Path] = []
    if bundled_bridge.is_file():
        candidates.append(bundled_bridge)
    if src_dir is not None:
        candidates.extend([
            src_dir / "scripts/gnome_wayland_bridge.py",
            src_dir / "gnome_wayland_bridge.py",
        ])
    copied = False
    for cand in candidates:
        if cand.is_file():
            DESKDIVE_SHARE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cand, DESKDIVE_BRIDGE)
            os.chmod(DESKDIVE_BRIDGE, 0o755)
            copied = True
            break
    if not copied and not DESKDIVE_BRIDGE.is_file():
        log.append("Warning: gnome_wayland_bridge.py not found")
    elif DESKDIVE_BRIDGE.is_file():
        os.chmod(DESKDIVE_BRIDGE, 0o755)

    _emit_progress(progress_cb, "Verifying ~/.config/deskdive/deskdive.toml…", pct(0.90), log)
    if not DESKDIVE_CFG.is_file():
        DESKDIVE_CFG_DIR.mkdir(parents=True, exist_ok=True)
        DESKDIVE_CFG.write_text(_DEFAULT_DESKDIVE_TOML, encoding="utf-8")
        os.chmod(DESKDIVE_CFG, 0o644)

    ok_final = DESKDIVE_BIN.is_file() and DESKDIVE_BRIDGE.is_file() and DESKDIVE_CFG.is_file()
    if ok_final:
        _emit_progress(progress_cb, "DeskDive installed and verified", pct(1.0), log)
        return True, "DeskDive installed and verified."
    return False, "DeskDive binary installed, but Wayland bridge or config is missing."


def install_engine(
    engine: str,
    progress_cb: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Install or repair 'tine', 'deskdive', or 'both'."""
    target = str(engine or "").strip().lower()
    if target not in ("tine", "deskdive", "both"):
        return {
            "ok": False,
            "engine": target,
            "message": f"Unknown engine '{engine}'. Expected 'tine', 'deskdive', or 'both'.",
            "log": [],
            "engines": get_engines_status(),
        }

    log: list[str] = []
    if target == "tine":
        ok, msg = _install_tine(progress_cb, log, 0, 100)
    elif target == "deskdive":
        ok, msg = _install_deskdive(progress_cb, log, 0, 100)
    else:
        ok_t, msg_t = _install_tine(progress_cb, log, 0, 50)
        ok_d, msg_d = _install_deskdive(progress_cb, log, 50, 50)
        ok = ok_t and ok_d
        msg = f"Tine: {msg_t} | DeskDive: {msg_d}"

    return {
        "ok": ok,
        "engine": target,
        "message": msg,
        "log": log,
        "engines": get_engines_status(),
    }
