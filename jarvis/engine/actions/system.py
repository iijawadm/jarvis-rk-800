"""System actions: volume, media (MPRIS), lock, sysinfo, timers, notifications.

Every function returns (ok: bool, message: str) so the engine can report
honestly instead of assuming success.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ... import paths

TIMERS_FILE = paths.DATA_DIR / "timers.json"


def _run(argv: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"{argv[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 1, "", str(exc)


# --------------------------------------------------------------------------
# volume
# --------------------------------------------------------------------------
def _sink() -> str:
    return "@DEFAULT_SINK@"


def volume_get() -> tuple[bool, str]:
    rc, out, err = _run(["pactl", "get-sink-volume", _sink()])
    if rc != 0:
        return False, f"Could not read volume: {err}"
    m = re.search(r"(\d+)%", out)
    if not m:
        return False, "Could not parse volume."
    muted = volume_is_muted()
    return True, f"Volume is {m.group(1)}%" + (" (muted)" if muted else "")


def volume_is_muted() -> bool:
    rc, out, _ = _run(["pactl", "get-sink-mute", _sink()])
    return rc == 0 and "yes" in out.lower()


def volume_set(level: int) -> tuple[bool, str]:
    level = max(0, min(150, int(level)))
    rc, _, err = _run(["pactl", "set-sink-volume", _sink(), f"{level}%"])
    if rc != 0:
        return False, f"Could not set volume: {err}"
    if volume_is_muted():
        _run(["pactl", "set-sink-mute", _sink(), "0"])
    return True, f"Volume set to {level}%."


def volume_step(delta: int) -> tuple[bool, str]:
    sign = "+" if delta >= 0 else "-"
    rc, _, err = _run(["pactl", "set-sink-volume", _sink(), f"{sign}{abs(delta)}%"])
    if rc != 0:
        return False, f"Could not change volume: {err}"
    ok, msg = volume_get()
    return True, msg if ok else "Volume adjusted."


def volume_mute(mute: bool) -> tuple[bool, str]:
    rc, _, err = _run(["pactl", "set-sink-mute", _sink(), "1" if mute else "0"])
    if rc != 0:
        return False, f"Could not {'mute' if mute else 'unmute'}: {err}"
    return True, "Muted." if mute else "Unmuted."


# --------------------------------------------------------------------------
# media (MPRIS over gdbus — playerctl is not installed here)
# --------------------------------------------------------------------------
MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"


def _mpris_players() -> list[str]:
    if not shutil.which("gdbus"):
        return []
    rc, out, _ = _run(
        ["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
         "--object-path", "/org/freedesktop/DBus",
         "--method", "org.freedesktop.DBus.ListNames"], timeout=3
    )
    if rc != 0:
        return []
    return sorted(set(re.findall(r"'(org\.mpris\.MediaPlayer2\.[^']+)'", out)))


def _mpris_call(player: str, method: str) -> tuple[int, str, str]:
    return _run(
        ["gdbus", "call", "--session", "--dest", player,
         "--object-path", MPRIS_PATH,
         "--method", f"org.mpris.MediaPlayer2.Player.{method}"], timeout=3
    )


def media_toggle() -> tuple[bool, str]:
    players = _mpris_players()
    if not players:
        return False, "No media player is running."
    rc, _, err = _mpris_call(players[0], "PlayPause")
    if rc != 0:
        return False, f"Media control failed: {err}"
    return True, "Done."


def media_next() -> tuple[bool, str]:
    players = _mpris_players()
    if not players:
        return False, "No media player is running."
    rc, _, err = _mpris_call(players[0], "Next")
    return (True, "Next track.") if rc == 0 else (False, f"Media control failed: {err}")


def media_prev() -> tuple[bool, str]:
    players = _mpris_players()
    if not players:
        return False, "No media player is running."
    rc, _, err = _mpris_call(players[0], "Previous")
    return (True, "Previous track.") if rc == 0 else (False, f"Media control failed: {err}")


def media_status() -> tuple[bool, str]:
    players = _mpris_players()
    if not players:
        return False, "Nothing is playing."
    p = players[0]
    rc, out, _ = _run(
        ["gdbus", "call", "--session", "--dest", p, "--object-path", MPRIS_PATH,
         "--method", "org.freedesktop.DBus.Properties.Get",
         "org.mpris.MediaPlayer2.Player", "Metadata"], timeout=3
    )
    if rc != 0:
        return False, "Could not read the current track."
    title = re.search(r"'xesam:title':\s*<'(.*?)'>", out)
    artist = re.search(r"'xesam:artist':\s*<\[(.*?)\]>", out)
    parts = []
    if title:
        parts.append(title.group(1))
    if artist:
        a = re.findall(r"'([^']*)'", artist.group(1))
        if a:
            parts.append("by " + ", ".join(a))
    if not parts:
        return True, "Something is playing, but the title is not exposed."
    return True, "Playing " + " ".join(parts) + "."


# --------------------------------------------------------------------------
# session
# --------------------------------------------------------------------------
def lock_screen() -> tuple[bool, str]:
    rc, _, err = _run(["loginctl", "lock-session"], timeout=4)
    if rc == 0:
        return True, "Locked."
    if shutil.which("xdg-screensaver"):
        rc2, _, _ = _run(["xdg-screensaver", "lock"], timeout=4)
        if rc2 == 0:
            return True, "Locked."
    return False, f"Could not lock the screen: {err}"


def power_off() -> tuple[bool, str]:
    """Shut down the machine via systemd-logind (no sudo required on desktop sessions)."""
    rc, _, err = _run(["systemctl", "poweroff"], timeout=5)
    if rc == 0:
        return True, "Shutting down now, sir."
    return False, f"Could not shut down: {err}"


def reboot() -> tuple[bool, str]:
    """Reboot the machine via systemd-logind (no sudo required)."""
    rc, _, err = _run(["systemctl", "reboot"], timeout=5)
    if rc == 0:
        return True, "Rebooting now, sir."
    return False, f"Could not reboot: {err}"


def suspend() -> tuple[bool, str]:
    """Put the machine to sleep via systemd-logind."""
    rc, _, err = _run(["systemctl", "suspend"], timeout=5)
    if rc == 0:
        return True, "Suspending now, sir."
    return False, f"Could not suspend: {err}"


def notify(title: str, body: str, icon: str = "dialog-information") -> None:
    if shutil.which("notify-send"):
        _run(["notify-send", "-a", "Jarvis RK 800", "-i", icon, title, body], timeout=4)


# --------------------------------------------------------------------------
# system info
# --------------------------------------------------------------------------
def _cpu_percent(interval: float = 0.15) -> float:
    def snap():
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            parts = [int(x) for x in fh.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return idle, total

    i1, t1 = snap()
    time.sleep(interval)
    i2, t2 = snap()
    dt = max(1, t2 - t1)
    return max(0.0, min(100.0, 100.0 * (1 - (i2 - i1) / dt)))


def _mem() -> dict:
    info = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])  # kB
    total = info["MemTotal"] / 1024 / 1024
    avail = info["MemAvailable"] / 1024 / 1024
    return {"total_gb": round(total, 1), "used_gb": round(total - avail, 1),
            "percent": round(100 * (total - avail) / total, 0)}


def _gpu() -> dict | None:
    if not shutil.which("nvidia-smi"):
        return None
    rc, out, _ = _run(
        ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
         "--format=csv,noheader,nounits"], timeout=3
    )
    if rc != 0 or not out:
        return None
    try:
        name, util, used, total, temp = [x.strip() for x in out.splitlines()[0].split(",")]
        return {"name": name, "util": int(util), "vram_used_mb": int(used),
                "vram_total_mb": int(total), "temp_c": int(temp)}
    except (ValueError, IndexError):
        return None


def sysinfo() -> tuple[bool, str, dict]:
    cpu = _cpu_percent()
    mem = _mem()
    du = shutil.disk_usage(str(Path.home()))
    disk_free = du.free / 1024 ** 3
    disk_pct = 100 * du.used / du.total
    gpu = _gpu()
    data = {"cpu_percent": round(cpu), "mem": mem,
            "disk_free_gb": round(disk_free, 1), "disk_used_percent": round(disk_pct),
            "gpu": gpu}

    parts = [f"CPU {round(cpu)}%", f"memory {mem['used_gb']} of {mem['total_gb']} GB used"]
    parts.append(f"{round(disk_free)} GB free on disk")
    if gpu:
        parts.append(f"GPU {gpu['util']}%, {gpu['vram_used_mb']} MB VRAM, {gpu['temp_c']}°C")
    return True, ", ".join(parts) + ".", data


# --------------------------------------------------------------------------
# timers / reminders
# --------------------------------------------------------------------------
class TimerRegistry:
    """In-process timers that survive engine restarts via timers.json."""

    def __init__(self, on_fire):
        self.on_fire = on_fire
        self._timers: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(TIMERS_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            return
        now = time.time()
        for tid, item in raw.items():
            if item.get("due", 0) > now:
                self._timers[tid] = item
                self._schedule(tid, item["due"] - now, item["label"])

    def _persist(self) -> None:
        paths.ensure_dirs()
        try:
            TIMERS_FILE.write_text(json.dumps(self._timers, indent=2))
            os.chmod(TIMERS_FILE, 0o600)
        except OSError:
            pass

    def _schedule(self, tid: str, delay: float, label: str) -> None:
        t = threading.Timer(max(0.1, delay), self._fire, args=(tid, label))
        t.daemon = True
        t.start()

    def _fire(self, tid: str, label: str) -> None:
        with self._lock:
            self._timers.pop(tid, None)
            self._persist()
        try:
            self.on_fire(label)
        except Exception:
            pass

    def add(self, seconds: float, label: str) -> str:
        tid = f"t{int(time.time() * 1000)}"
        due = time.time() + seconds
        with self._lock:
            self._timers[tid] = {"due": due, "label": label, "created": time.time()}
            self._persist()
        self._schedule(tid, seconds, label)
        return tid

    def list(self) -> list[dict]:
        with self._lock:
            return [
                {"id": k, "label": v["label"], "in_seconds": max(0, round(v["due"] - time.time()))}
                for k, v in self._timers.items()
            ]

    def cancel_all(self) -> int:
        with self._lock:
            n = len(self._timers)
            self._timers.clear()
            self._persist()
        return n


def human_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m} minute{'s' if m != 1 else ''}" + (f" {s} seconds" if s else "")
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h} hour{'s' if h != 1 else ''}" + (f" {m} minutes" if m else "")
