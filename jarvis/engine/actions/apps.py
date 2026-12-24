"""Application launching via .desktop entries (fuzzy, no shell injection)."""
from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

DESKTOP_DIRS = [
    Path("/usr/share/applications"),
    Path("/usr/local/share/applications"),
    Path.home() / ".local/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local/share/flatpak/exports/share/applications",
]

_ALIASES = {
    "vivaldi": ["com.vivaldi.Vivaldi", "vivaldi-stable", "vivaldi"],
    "فيفالدي": ["com.vivaldi.Vivaldi", "vivaldi-stable", "vivaldi"],
    "browser": ["com.vivaldi.Vivaldi", "vivaldi-stable", "firefox", "chromium", "brave", "google-chrome"],
    "المتصفح": ["com.vivaldi.Vivaldi", "vivaldi-stable", "firefox", "chromium"],
    "chrome": ["google-chrome", "chromium", "brave"],
    "كروم": ["google-chrome", "chromium", "brave"],
    "فايرفوكس": ["firefox", "org.mozilla.firefox"],
    "terminal": ["org.gnome.Console", "gnome-terminal", "konsole", "alacritty", "kitty"],
    "الطرفية": ["org.gnome.Console", "gnome-terminal", "konsole"],
    "files": ["org.gnome.Nautilus", "nautilus", "dolphin"],
    "الملفات": ["org.gnome.Nautilus", "nautilus", "dolphin"],
    "file manager": ["org.gnome.Nautilus", "nautilus"],
    "settings": ["org.gnome.Settings", "gnome-control-center"],
    "الاعدادات": ["org.gnome.Settings", "gnome-control-center"],
    "calculator": ["org.gnome.Calculator", "gnome-calculator", "kcalc"],
    "الحاسبة": ["org.gnome.Calculator", "gnome-calculator", "kcalc"],
    "editor": ["org.gnome.TextEditor", "gedit", "code", "kate"],
    "code": ["code", "codium", "vscodium"],
    "كود": ["code", "codium", "vscodium"],
    "opencode": ["ai.opencode.desktop", "opencode-desktop", "ai.opencode", "opencode"],
    "open code": ["ai.opencode.desktop", "opencode-desktop", "ai.opencode", "opencode"],
    "اوبن كود": ["ai.opencode.desktop", "opencode-desktop", "ai.opencode", "opencode"],
    "أوبن كود": ["ai.opencode.desktop", "opencode-desktop", "ai.opencode", "opencode"],
    "antigravity": ["antigravity"],
    "anti-gravity": ["antigravity"],
    "anti gravity": ["antigravity"],
    "integrivity": ["antigravity"],
    "anti grav": ["antigravity"],
    "انتي جرافيتي": ["antigravity"],
    "انتيغرافيتي": ["antigravity"],
    "music": ["spotify", "rhythmbox", "org.gnome.Music"],
    "سبوتيفاي": ["spotify", "com.spotify.Client"],
    "تليجرام": ["org.telegram.desktop", "telegramdesktop"],
    "telegram": ["org.telegram.desktop", "telegramdesktop"],
    "stremio": ["com.stremio.Stremio", "stremio"],
    "streamio": ["com.stremio.Stremio", "stremio"],
    "ستريميو": ["com.stremio.Stremio", "stremio"],
    "ستريمو": ["com.stremio.Stremio", "stremio"],
    "steam": ["steam", "com.valvesoftware.Steam"],
    "ستيم": ["steam", "com.valvesoftware.Steam"],
    "whatsapp": ["com.rtosta.zapzap", "whatsapp"],
    "واتساب": ["com.rtosta.zapzap", "whatsapp"],
    "obsidian": ["md.obsidian.Obsidian", "obsidian"],
    "اوبسيديان": ["md.obsidian.Obsidian", "obsidian"],
    "xmind": ["net.xmind.XMind", "xmind"],
    "video": ["vlc", "mpv", "org.gnome.Totem"],
    "notes": ["md.obsidian.Obsidian", "obsidian", "joplin", "org.gnome.Notes"],
}


def _gui_env() -> dict[str, str]:
    """Ensure GUI launches work even when triggered from systemd/OpenCode/Telegram."""
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    if not env.get("WAYLAND_DISPLAY"):
        wl = Path(env["XDG_RUNTIME_DIR"]) / "wayland-0"
        if wl.exists():
            env["WAYLAND_DISPLAY"] = "wayland-0"
    env.setdefault("DISPLAY", ":0")
    data_dirs = env.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    extra_dirs = [
        str(Path.home() / ".local/share/flatpak/exports/share"),
        "/var/lib/flatpak/exports/share",
    ]
    parts = [p for p in data_dirs.split(":") if p]
    for d in extra_dirs:
        if d not in parts:
            parts.insert(0, d)
    env["XDG_DATA_DIRS"] = ":".join(parts)
    return env


@dataclass(frozen=True)
class AppEntry:
    desktop_id: str
    name: str
    exec_line: str
    icon: str
    path: Path

    @property
    def key(self) -> str:
        return f"{self.name} {self.desktop_id}".lower()


def _parse_desktop(path: Path) -> AppEntry | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_entry = False
    vals: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line or line.startswith("#"):
            continue
        k, v = line.split("=", 1)
        vals.setdefault(k.strip(), v.strip())
    if vals.get("Type") != "Application":
        return None
    if vals.get("NoDisplay", "").lower() == "true":
        return None
    if vals.get("Hidden", "").lower() == "true":
        return None
    exec_line = vals.get("Exec", "")
    if not exec_line:
        return None
    return AppEntry(
        desktop_id=path.stem,
        name=vals.get("Name", path.stem),
        exec_line=exec_line,
        icon=vals.get("Icon", ""),
        path=path,
    )


_cache: list[AppEntry] | None = None
_cache_ts: float = 0.0


def entries(force: bool = False) -> list[AppEntry]:
    global _cache, _cache_ts
    import time

    now = time.time()
    if _cache is not None and not force and now - _cache_ts < 300:
        return _cache
    found: dict[str, AppEntry] = {}
    for d in DESKTOP_DIRS:
        if not d.is_dir():
            continue
        for p in d.glob("*.desktop"):
            e = _parse_desktop(p)
            if e and e.desktop_id not in found:
                found[e.desktop_id] = e
    _cache = sorted(found.values(), key=lambda e: e.name.lower())
    _cache_ts = now
    return _cache


def resolve(query: str) -> AppEntry | None:
    """Fuzzy-match a spoken app name to a desktop entry."""
    q = re.sub(r"\s+", " ", query.strip().lower())
    if not q:
        return None
    all_entries = entries()

    # 0. explicit aliases
    for alias, candidates in _ALIASES.items():
        if q == alias or q.startswith(alias + " "):
            for cand in candidates:
                for e in all_entries:
                    if e.desktop_id.lower() == cand.lower():
                        return e

    # 1. exact desktop id / name
    for e in all_entries:
        if q in (e.desktop_id.lower(), e.name.lower()):
            return e

    # 2. word-boundary prefix on name
    for e in all_entries:
        n = e.name.lower()
        if n.startswith(q) or q in n.split():
            return e

    # 3. substring in the combined key
    for e in all_entries:
        if q in e.key:
            return e

    # 4. fuzzy
    scored = []
    for e in all_entries:
        ratio = max(
            difflib.SequenceMatcher(None, q, e.name.lower()).ratio(),
            difflib.SequenceMatcher(None, q, e.desktop_id.lower()).ratio(),
        )
        if ratio > 0.62:
            scored.append((ratio, e))
    if scored:
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1]
    return None


def _exec_argv(exec_line: str) -> list[str]:
    """Turn a .desktop Exec line into argv without invoking a shell."""
    # drop field codes (%f %U %i ...) and common prefixes
    cleaned = re.sub(r"%[fFuUdDnNickvm]", "", exec_line).strip()
    try:
        import shlex

        argv = shlex.split(cleaned)
    except ValueError:
        argv = cleaned.split()
    if argv and argv[0] == "env":
        argv = argv[1:]
    return [a for a in argv if a]


def search(query: str = "", limit: int = 12) -> list[tuple[float, AppEntry]]:
    """Return fuzzy-scored desktop entries matching query (or all sorted if empty)."""
    q = re.sub(r"\s+", " ", (query or "").strip().lower())
    all_entries = entries()
    if not q:
        return [(1.0, e) for e in all_entries[:limit]]
    scored: list[tuple[float, AppEntry]] = []
    for e in all_entries:
        n = e.name.lower()
        did = e.desktop_id.lower()
        if q in (n, did):
            score = 1.0
        elif n.startswith(q) or q in n.split():
            score = 0.92
        elif q in e.key:
            score = 0.85
        else:
            score = max(
                difflib.SequenceMatcher(None, q, n).ratio(),
                difflib.SequenceMatcher(None, q, did).ratio(),
                difflib.SequenceMatcher(None, q, did.split(".")[-1]).ratio(),
            )
        if score >= 0.55:
            scored.append((score, e))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:limit]


def launch(query: str) -> tuple[bool, str, AppEntry | None]:
    """Launch an app. Returns (ok, message, entry)."""
    e = resolve(query)
    if not e:
        return False, f"I couldn't find an application called “{query}”.", None

    env = _gui_env()

    # preferred: gtk-launch (handles DBus activation, StartupNotify, flatpak)
    if shutil.which("gtk-launch"):
        try:
            subprocess.Popen(
                ["gtk-launch", e.desktop_id],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
            return True, f"Opened {e.name}.", e
        except OSError:
            pass

    argv = _exec_argv(e.exec_line)
    if not argv:
        return False, f"{e.name} has no runnable command.", e
    try:
        subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        return True, f"Opened {e.name}.", e
    except (OSError, ValueError) as exc:
        return False, f"Could not start {e.name}: {exc}", e


def _default_web_browser_desktop_id() -> str:
    exe = shutil.which("xdg-settings")
    if not exe:
        return ""
    try:
        out = subprocess.run(
            [exe, "get", "default-web-browser"],
            capture_output=True, text=True, timeout=5,
        )
        val = (out.stdout or "").strip()
        if "=" in val:
            val = val.split("=", 1)[1].strip()
        return val.strip()
    except Exception:
        return ""


def launch_default_browser() -> tuple[bool, str, AppEntry | None]:
    """Open the system DEFAULT browser (xdg-settings -> gtk-launch; else xdg-open)."""
    did = _default_web_browser_desktop_id()
    if did and shutil.which("gtk-launch"):
        try:
            subprocess.Popen(
                ["gtk-launch", did],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, "Opened your default browser.", None
        except OSError:
            pass
    exe = shutil.which("xdg-open") or shutil.which("gio")
    if not exe:
        return False, "No xdg-open available to open a browser.", None
    argv = [exe, "https://example.com"]
    if exe.endswith("gio"):
        argv = [exe, "open", "https://example.com"]
    try:
        subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True, "Opened your default browser.", None
    except (OSError, ValueError) as exc:
        return False, f"Could not open a browser: {exc}.", None


def launch_many(queries: list[str]) -> tuple[bool, str]:
    """Launch one or more apps cleanly and summarize what opened."""
    opened: list[str] = []
    failed: list[str] = []
    seen_ids: set[str] = set()
    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        ok, _msg, entry = launch(q)
        if ok:
            label = entry.name if entry else q
            did = entry.desktop_id if entry else q.lower()
            if did not in seen_ids:
                seen_ids.add(did)
                opened.append(label)
        else:
            failed.append(q)
    if opened and not failed:
        if len(opened) == 1:
            return True, f"Opened {opened[0]}."
        joined = ", ".join(opened[:-1]) + f" and {opened[-1]}"
        return True, f"Opened {joined}."
    if opened and failed:
        return True, f"Opened {', '.join(opened)}. Couldn't find {', '.join(failed)}."
    if failed:
        return False, f"I couldn't find {', '.join(failed)}."
    return False, "No application specified."


def list_names() -> list[str]:
    return [e.name for e in entries()]
