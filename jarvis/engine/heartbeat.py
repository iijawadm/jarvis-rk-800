"""OpenClaw-style periodic Heartbeat for Jarvis RK 800.

Every `heartbeat.interval_minutes` (default 60 min):
1. Reads pending tasks from `~/.local/share/jarvis-rk-800/HEARTBEAT.md`.
2. Runs one check-in turn through Jarvis's pinned single OpenCode `build` session
   (strict 3-tier fallback: OpenCode Free -> Free-LLM Auto Router -> Local Ollama).
3. Sends the resulting check-in / task report to Telegram (`@jarvis_rk800_bot` via the
   user's existing OpenCode Telegram bridge config), GNOME desktop notification, and
   the Jarvis Dashboard IPC stream (and optionally speaks aloud if enabled).
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from .. import paths
from .actions import system, vitals

HEARTBEAT_FILE = paths.DATA_DIR / "HEARTBEAT.md"
TELEGRAM_BRIDGE_CFG = Path.home() / ".config/opencode/telegram-bridge/config.json"

SEED = """# JARVIS RK 800 — Heartbeat Tasks

Every hour Jarvis checks this file, executes or follows up on unchecked `[ ]` items,
and messages you on Telegram + desktop notifications.

Each heartbeat always reports real readings, never invented ones:
- CPU, GPU and overall device temperatures
- Estimated room temperature (heuristic, labelled تقديري)
- Current local weather (when configured)
- Running GUI apps
- One rotating self-improvement note from IMPROVEMENTS.md
- Pending task status

## Pending Tasks
- (Add tasks here or say "add heartbeat task ...")
"""


class HeartbeatStore:
    def __init__(self, path: Path | None = None):
        paths.ensure_dirs()
        self.path = Path(path or HEARTBEAT_FILE)
        if not self.path.exists():
            self.path.write_text(SEED, encoding="utf-8")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def pending_tasks(self) -> list[str]:
        tasks: list[str] = []
        for line in self.read().splitlines():
            s = line.strip()
            if s.startswith("- [ ]"):
                item = s[5:].strip()
                if item:
                    tasks.append(item)
        return tasks

    def add_task(self, task: str) -> bool:
        task = str(task or "").strip()
        if not task:
            return False
        text = self.read()
        entry = f"- [ ] {task} (added {time.strftime('%Y-%m-%d %H:%M')})\n"
        if "## Pending Tasks" in text:
            idx = text.index("## Pending Tasks") + len("## Pending Tasks")
            text = text[:idx] + "\n" + entry + text[idx:].lstrip("\n")
        else:
            text = text.rstrip() + "\n\n## Pending Tasks\n" + entry
        try:
            self.path.write_text(text, encoding="utf-8")
            os.chmod(self.path, 0o600)
            return True
        except OSError:
            return False


def _t(v: float | None) -> str:
    return f"{round(v)}°" if v is not None else "—"


def _readings() -> tuple[str, str]:
    """Collect real readings once.

    Returns (prompt_block, report_block): the first feeds the LLM, the second is
    a ready-to-send Arabic report used when no LLM turn is needed or it fails.
    """
    w = vitals.weather()
    temps = vitals.temperatures(w["temp_c"] if w else None)
    apps = vitals.running_apps()
    improvement = vitals.improvement_line()

    prompt_lines = [
        f"- CPU temperature: {_t(temps['cpu_c'])}",
        f"- GPU temperature: {_t(temps['gpu_c'])}"
        + (f" (util {temps['gpu']['util']}%, VRAM {temps['gpu']['vram_used_mb']}/{temps['gpu']['vram_total_mb']} MB)"
           if temps.get("gpu") else ""),
        f"- Overall device temperature: {_t(temps['device_c'])}",
        f"- Estimated room temperature: {_t(temps['room_c'])} (heuristic guess)",
    ]
    if w:
        prompt_lines.append(
            f"- Weather in {vitals.PLACE_AR}: {w['temp_c']}°C, {w['desc']}, "
            f"feels {w['feels_c']}°C, humidity {w['humidity']}%, wind {w['wind_kmh']} km/h"
        )
    else:
        prompt_lines.append("- Local weather: not configured")
    prompt_lines.append("- Running GUI apps: " + (", ".join(apps) if apps else "none detected"))
    prompt_lines.append("- Recent self-improvements: " + (improvement or "none logged"))

    report_lines = [
        f"🌡️ المعالج {_t(temps['cpu_c'])} · كرت الشاشة {_t(temps['gpu_c'])} · "
        f"الجهاز {_t(temps['device_c'])} · الغرفة ~{_t(temps['room_c'])} (تقديري)",
    ]
    if w:
        report_lines.append(
            f"🌤️ {vitals.PLACE_AR}: {round(w['temp_c'])}° {w['desc']} · محسوس {round(w['feels_c'])}° · "
            f"رطوبة {w['humidity']}% · رياح {round(w['wind_kmh'])} كم/س"
        )
    else:
        report_lines.append(f"🌤️ {vitals.PLACE_AR}: تعذّر جلب الطقس هالمرة")
    report_lines.append("💻 شغّال: " + ("، ".join(apps) if apps else "ما في تطبيقات واجهة ظاهرة"))
    report_lines.append("🆕 جديد عندي: " + (improvement or "لا جديد اليوم، بس أراجع وأتعلّم"))
    return "\n".join(prompt_lines), "\n".join(report_lines)


def send_telegram(text: str, timeout: float = 15.0) -> tuple[bool, str]:
    """Send a Telegram message using the user's OpenCode Telegram bridge (SNI-aware)."""
    if not TELEGRAM_BRIDGE_CFG.is_file():
        return False, "telegram bridge config not found"
    try:
        cfg = json.loads(TELEGRAM_BRIDGE_CFG.read_text(encoding="utf-8"))
        token = str(cfg.get("bot_token") or "").strip()
        chats = cfg.get("allowed_chat_ids") or cfg.get("allowed_user_ids") or []
        if not token or not chats:
            return False, "telegram token or chat_id missing"
        # Prefer the bridge's SNI-override-capable TG client so DPI networks work reliably.
        bridge_py = TELEGRAM_BRIDGE_CFG.parent / "bridge.py"
        if bridge_py.is_file():
            import importlib.util
            spec = importlib.util.spec_from_file_location("opencode_tg_bridge", str(bridge_py))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                mod.TG(token).send(chats[0], text[:3900])
                return True, "sent"
        payload = json.dumps({"chat_id": chats[0], "text": text[:3900]}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            res = json.loads(resp.read().decode("utf-8", "replace"))
            return bool(res.get("ok")), "sent" if res.get("ok") else "telegram api error"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


class HeartbeatRunner:
    """Periodic background scheduler inside the Jarvis RK 800 daemon."""

    def __init__(
        self,
        cfg: dict,
        router,
        *,
        on_result: Callable[[str, str], None] | None = None,
        log=None,
    ):
        self.cfg = cfg
        self.router = router
        self.on_result = on_result
        self.log = log
        self.store = HeartbeatStore()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_lock = threading.Lock()
        self._last_run = 0.0
        self._last_reply = ""
        self._last_telegram_ok: bool | None = None

    def _hb_cfg(self) -> dict:
        return self.cfg.get("heartbeat", {}) if isinstance(self.cfg, dict) else {}

    def interval_seconds(self) -> float:
        mins = float(self._hb_cfg().get("interval_minutes", 60))
        return max(300.0, min(86400.0, mins * 60.0))

    def enabled(self) -> bool:
        return bool(self._hb_cfg().get("enabled", True))

    def status(self) -> dict:
        return {
            "enabled": self.enabled(),
            "interval_minutes": round(self.interval_seconds() / 60.0),
            "pending_tasks": len(self.store.pending_tasks()),
            "last_run": self._last_run,
            "last_telegram_ok": self._last_telegram_ok,
            "file": str(self.store.path),
        }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            wait_s = self.interval_seconds()
            # Sleep in small slices so shutdown/config changes are responsive
            deadline = time.monotonic() + wait_s
            while not self._stop.is_set() and time.monotonic() < deadline:
                self._stop.wait(min(15.0, max(0.5, deadline - time.monotonic())))
            if self._stop.is_set():
                break
            if self.enabled():
                self.run_once(reason="scheduled")

    def run_once(self, *, reason: str = "manual") -> tuple[bool, str]:
        """Execute one heartbeat check-in immediately."""
        if not self._run_lock.acquire(blocking=False):
            return False, "Heartbeat is already running."
        try:
            tasks = self.store.pending_tasks()
            ok_sys, sys_msg, _ = system.sysinfo()
            now_str = time.strftime("%I:%M %p").lstrip("0")
            readings, report = _readings()
            if tasks:
                task_block = "\n".join(f"- {t}" for t in tasks[:10])
                prompt = (
                    f"[JARVIS HOURLY HEARTBEAT — {now_str}]\n"
                    f"System status: {sys_msg if ok_sys else 'unknown'}\n"
                    "Real readings already collected (do not invent or change them):\n"
                    f"{readings}\n"
                    f"Pending HEARTBEAT.md tasks:\n{task_block}\n\n"
                    "Execute or check on these tasks if safe, then answer with the heartbeat "
                    "report in Arabic (Levantine-friendly, natural) using exactly this compact "
                    "shape, one short line each, no markdown:\n"
                    "🌡️ المعالج ... · كرت الشاشة ... · الجهاز ... · الغرفة ~... (تقديري)\n"
                    "🌤️ الطقس: ...\n"
                    "💻 شغّال: ...\n"
                    "🆕 جديد عندي: ...\n"
                    "📋 المهام: حالة كل مهمة بسطر قصير\n"
                    "Use the exact temperature/weather/app readings above."
                )
                reply = self.router.answer(prompt, lang="ar")
                got = reply.text.strip() if reply.ok and reply.text.strip() else ""
                if got and ("🌡️" in got or ("المعالج" in got and "كرت الشاشة" in got)):
                    text = got
                else:
                    text = report + "\n📋 المهام: " + "؛ ".join(tasks[:3])
                source = reply.source if reply.ok else "heartbeat"
            else:
                # No LLM turn needed: the report is built from real readings and
                # always contains every requested field.
                text = report + "\n✅ ما في مهام معلقة"
                source = "heartbeat"
            self._last_run = time.time()
            self._last_reply = text

            hb = self._hb_cfg()
            if hb.get("notify_enabled", True):
                system.notify("Jarvis RK 800 — Heartbeat", text[:240], "com.jarvis.rk800")

            tg_ok = None
            if hb.get("telegram_enabled", True):
                tg_ok, _tg_msg = send_telegram(f"🤖 Jarvis Heartbeat ({now_str}):\n{text}")
                self._last_telegram_ok = tg_ok

            if self.on_result:
                try:
                    self.on_result(text, source)
                except Exception:
                    pass

            if self.log:
                self.log.write(
                    "heartbeat",
                    category="heartbeat",
                    result="ok",
                    source=source,
                    params={"reason": reason, "tasks": len(tasks), "telegram": tg_ok},
                )
            return True, text
        finally:
            self._run_lock.release()
