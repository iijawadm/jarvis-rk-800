"""Heartbeat vitals: temperatures, ambient guess, local weather, running apps.

Everything here is best-effort and must never raise: the heartbeat should still
fire with whatever subset of readings is available.  Readings that cannot be
collected are simply omitted so Jarvis never invents them.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
import urllib.parse
import urllib.request

from ... import paths

# Location configured via env vars (JARVIS_WEATHER_LAT, JARVIS_WEATHER_LON, JARVIS_WEATHER_PLACE)
# Defaults to empty so no personal location is leaked in public builds.
_LAT_ENV = os.environ.get("JARVIS_WEATHER_LAT", "").strip()
_LON_ENV = os.environ.get("JARVIS_WEATHER_LON", "").strip()
LAT: float | None = float(_LAT_ENV) if _LAT_ENV else None
LON: float | None = float(_LON_ENV) if _LON_ENV else None
PLACE_AR = os.environ.get("JARVIS_WEATHER_PLACE", "الموقع المحلي").strip() or "الموقع المحلي"
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_TTL = 20 * 60
IMPROVEMENTS_FILE = paths.DATA_DIR / "IMPROVEMENTS.md"
WEATHER_CACHE = paths.DATA_DIR / "weather-cache.json"

WMO_AR = {
    0: "صافي", 1: "صافٍ غالباً", 2: "غائم جزئياً", 3: "غائم",
    45: "ضباب", 48: "ضباب متجمد",
    51: "رذاذ خفيف", 53: "رذاذ", 55: "رذاذ كثيف",
    56: "رذاذ متجمد", 57: "رذاذ متجمد كثيف",
    61: "مطر خفيف", 63: "مطر", 65: "مطر غزير",
    66: "مطر متجمد", 67: "مطر متجمد غزير",
    71: "ثلج خفيف", 73: "ثلج", 75: "ثلج كثيف", 77: "حبيبات ثلج",
    80: "زخات مطر خفيفة", 81: "زخات مطر", 82: "زخات مطر غزيرة",
    85: "زخات ثلج", 86: "زخات ثلج كثيفة",
    95: "عاصفة رعدية", 96: "عاصفة رعدية مع برد", 99: "عاصفة رعدية شديدة",
}


def _num(path: pathlib.Path) -> float | None:
    try:
        return float(path.read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def _hwmon_temps() -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    base = pathlib.Path("/sys/class/hwmon")
    try:
        entries = list(base.glob("hwmon*"))
    except OSError:
        return out
    for h in entries:
        try:
            name = (h / "name").read_text().strip()
        except OSError:
            continue
        vals: list[float] = []
        for f in sorted(h.glob("temp*_input")):
            v = _num(f)
            if v is not None and 0 < v < 120:
                vals.append(round(v, 1))
        if vals:
            out.setdefault(name, []).extend(vals)
    return out


def _nvidia() -> dict | None:
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return None
        parts = [x.strip() for x in p.stdout.strip().splitlines()[0].split(",")]
        temp = float(parts[0])
        return {
            "temp_c": round(temp, 1),
            "util": int(float(parts[1])),
            "vram_used_mb": int(float(parts[2])),
            "vram_total_mb": int(float(parts[3])),
        }
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def temperatures(outside_c: float | None = None) -> dict:
    """CPU / GPU / overall-device / estimated-room temperatures in °C.

    `outside_c` (current outdoor temperature) refines the room guess; without it
    the ACPI chassis sensor is used as a rough ambient proxy.
    """
    hw = _hwmon_temps()
    cpu: float | None = None
    for key in ("k10temp", "coretemp", "zenpower"):
        vals = hw.get(key) or []
        if vals:
            # Tctl / Package first (hwmon temp1), otherwise the hottest core.
            cpu = round(vals[0], 1) if key != "coretemp" else round(max(vals), 1)
            break
    ambient = None
    if hw.get("acpitz"):
        ambient = round(hw["acpitz"][0], 1)

    gpu = _nvidia()
    gpu_c = gpu["temp_c"] if gpu else None
    if gpu_c is None:
        for key in ("amdgpu", "nouveau"):
            if hw.get(key):
                gpu_c = round(max(hw[key]), 1)
                break

    known = [v for v in (cpu, gpu_c, ambient) if v is not None]
    device_c = round(max(known), 1) if known else None

    # Room guess. The ACPI zone sits on the board and soaks up heat under load,
    # so anchor it to the outdoor reading when available: indoors is normally
    # warmer than outside, but never hotter than the chassis sensor.
    room = ambient
    if room is not None and outside_c is not None:
        if outside_c <= 28:
            room = min(room, outside_c + 8.0)
        else:
            room = min(room, outside_c - 2.0)
    elif room is None and cpu is not None and gpu_c is not None:
        room = round(max(8.0, min(cpu, gpu_c) - 6.0), 1)
    if room is not None:
        room = round(max(8.0, min(38.0, room)), 1)

    return {
        "cpu_c": cpu,
        "gpu_c": gpu_c,
        "device_c": device_c,
        "room_c": room,
        "gpu": gpu,
    }


def _weather_cache_read() -> dict | None:
    try:
        raw = json.loads(WEATHER_CACHE.read_text())
        if time.time() - float(raw.get("_ts", 0)) < WEATHER_TTL:
            raw.pop("_ts", None)
            return raw
    except (OSError, ValueError, TypeError):
        pass
    return None


def weather() -> dict | None:
    """Current local weather via Open-Meteo (no API key), cached 20 min."""
    if LAT is None or LON is None:
        return None
    cached = _weather_cache_read()
    if cached:
        return cached
    params = urllib.parse.urlencode({
        "latitude": LAT,
        "longitude": LON,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
        "timezone": os.environ.get("TZ") or "auto",
    })
    try:
        req = urllib.request.Request(
            f"{WEATHER_URL}?{params}",
            headers={"User-Agent": "jarvis-rk800/1.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            cur = (json.loads(resp.read().decode("utf-8", "replace")) or {}).get("current") or {}
        code = int(cur.get("weather_code", -1))
        data = {
            "temp_c": round(float(cur["temperature_2m"]), 1),
            "feels_c": round(float(cur["apparent_temperature"]), 1),
            "humidity": int(cur.get("relative_humidity_2m", 0)),
            "wind_kmh": round(float(cur.get("wind_speed_10m", 0)), 1),
            "code": code,
            "desc": WMO_AR.get(code, "غير معروف"),
        }
        try:
            WEATHER_CACHE.write_text(json.dumps({**data, "_ts": time.time()}, ensure_ascii=False))
        except OSError:
            pass
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


_APP_NAMES = {
    "firefox": "Firefox", "chrome": "Chrome", "chromium": "Chromium",
    "vivaldi": "Vivaldi", "brave": "Brave", "opera": "Opera",
    "steamwebhelper": "Steam", "steam": "Steam",
    "telegram-desktop": "Telegram", "telegram": "Telegram",
    "discord": "Discord", "spotify": "Spotify",
    "code-insiders": "VS Code", "code": "VS Code",
    "obsidian": "Obsidian", "nautilus": "Files",
    "gnome-terminal": "Terminal", "kgx": "Console", "konsole": "Konsole",
    "alacritty": "Alacritty", "kitty": "Kitty", "wezterm": "WezTerm",
    "mpv": "mpv", "vlc": "VLC", "celluloid": "Celluloid",
    "gimp": "GIMP", "soffice": "LibreOffice", "libreoffice": "LibreOffice",
    "thunderbird": "Thunderbird", "evolution": "Evolution",
    "qemu-system": "QEMU VM", "virt-manager": "Virt-Manager",
    "docker desktop": "Docker Desktop", "docker-desktop": "Docker Desktop",
    "antigravity": "Antigravity", "opencode-cli": "OpenCode",
    "stremio": "Stremio", "heroic": "Heroic", "lutris": "Lutris",
    "gnome-software": "GNOME Software", "transmission": "Transmission",
    "keepassxc": "KeePassXC", "virt-viewer": "Virt-Viewer",
}
_SKIP = {
    "gnome-shell", "xwayland", "dbus-daemon", "dbus-broker", "pipewire",
    "wireplumber", "gjs", "gsd-", "xdg-desktop-por", "xdg-dbus-proxy",
    "bwrap", "bash", "sh", "python", "python3", "node", "npm", "nvidia-smi",
    "at-spi2-registr", "dconf-service", "gnome-keyring-d", "gvfsd",
    "ibus-", "p11-kit-server", "pw-cat", "pipewire-pulse", "srt-",
    "flatpak-session", "goa-daemon", "localsearch", "mutter-x11-fram",
    "chrome_crashpad", "chrome-devtools", "browse", "packet", "pv-adverb",
    "language_server", "sidecar-web-ser", "virtiofsd", "x86_64-linux-gn",
}


def running_apps(limit: int = 8) -> list[str]:
    """User-facing graphical apps, ordered by resident memory (best effort)."""
    uid = os.getuid()
    found: dict[str, int] = {}
    try:
        procs = list(pathlib.Path("/proc").iterdir())
    except OSError:
        return []
    for p in procs:
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != uid:
                continue
            env = (p / "environ").read_bytes()
            if b"WAYLAND_DISPLAY=" not in env and b"DISPLAY=:" not in env:
                continue
            comm = (p / "comm").read_text().strip().lower()
        except (OSError, ValueError):
            continue
        if not comm or any(comm == s or comm.startswith(s) for s in _SKIP):
            continue
        label = None
        for key in sorted(_APP_NAMES, key=len, reverse=True):
            if comm == key or comm.startswith(key):
                label = _APP_NAMES[key]
                break
        if not label:
            continue
        try:
            rss = 0
            for line in (p / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                    break
        except (OSError, ValueError):
            rss = 0
        found[label] = found.get(label, 0) + rss
    return [name for name, _ in sorted(found.items(), key=lambda kv: kv[1], reverse=True)[:limit]]


def recent_improvements(limit: int = 5) -> list[str]:
    try:
        lines = IMPROVEMENTS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    items = []
    for line in lines:
        s = line.strip()
        if s.startswith("- "):
            item = s[2:].strip()
            if item and not item.startswith("("):
                items.append(item)
    return items[-limit:]


def improvement_line() -> str | None:
    """Rotate through the newest improvements so each heartbeat says something new."""
    items = recent_improvements()
    if not items:
        return None
    return items[int(time.time() // 3600) % len(items)]
