"""Reusable OpenCode CLI brain pinned to ONE persistent 'JARVIS RK 800' build session.

- Runs OpenCode CLI with `--agent build --auto` so Jarvis has real PC/terminal/file control.
- Pins all OpenCode turns (across all free OpenCode models AND Free-LLM Auto Router) to ONE
  single persistent session ID persisted in `~/.local/state/jarvis-rk-800/opencode_session.json`
  titled `"JARVIS RK 800"` — never creating spam sessions on every request.
- Rotates across configured free OpenCode models with per-model cooldowns.
- Supports `opencode_ephemeral=True` exclusively for automated self-tests so test runs leave
  zero stray sessions in OpenCode Desktop.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ... import logging as rklog
from ... import paths as rkpaths

AGENT = "build"
SESSION_TITLE = "JARVIS RK 800"

DEFAULT_FREE_MODELS = [
    "opencode/nemotron-3.5-lightning-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/hy4-flash-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/flint-40b-free",
    "opencode/beam-free",
]

_SECRET_PATTERNS = (
    re.compile(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"\bfllm-[A-Za-z0-9]+\b"),
    re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}\b"),
)

_SESSION_LOCK = threading.Lock()


@dataclass
class Reply:
    text: str = ""
    ok: bool = False
    source: str = "none"
    error: str | None = None
    latency_total: float = 0.0
    latency_first: float = 0.0
    extra: dict = field(default_factory=dict)


def scrub(text: str, max_len: int | None = None) -> str:
    """Remove credential-shaped strings before they reach logs, prompts or IPC status."""
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("<redacted>", out)
    if max_len is not None and len(out) > max_len:
        return out[:max_len]
    return out


def _session_file() -> Path:
    return rkpaths.STATE_DIR / "opencode_session.json"


def load_shared_session_id() -> str | None:
    with _SESSION_LOCK:
        try:
            data = json.loads(_session_file().read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("session_id"):
                return str(data["session_id"]).strip()
        except (OSError, ValueError):
            pass
    return None


def save_shared_session_id(sid: str | None) -> None:
    with _SESSION_LOCK:
        path = _session_file()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"session_id": sid, "title": SESSION_TITLE, "updated": time.time()} if sid else {}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass


def _live_service() -> tuple[str, dict[str, str]] | None:
    """Return (base_url, auth_headers) for the running OpenCode background service."""
    for rel in ("~/.local/state/opencode/service.json", "~/.config/opencode/service.json"):
        path = Path(os.path.expanduser(rel))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        url = str(data.get("url") or "").strip().rstrip("/")
        pw = str(data.get("password") or "").strip()
        if url and pw:
            token = base64.b64encode(f"opencode:{pw}".encode("utf-8")).decode("ascii")
            return url, {"Authorization": f"Basic {token}"}
    return None


def _opencode_db_path() -> Path:
    return Path.home() / ".local/share/opencode/opencode.db"


def list_live_sessions(limit: int = 15) -> list[dict[str, str | int]]:
    """List recent non-archived OpenCode sessions ordered by most recently viewed/updated."""
    db = _opencode_db_path()
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.5)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, COALESCE(title, ''), COALESCE(directory, ''),
                       COALESCE(time_viewed, 0), COALESCE(time_updated, 0)
                FROM session_v2
                WHERE time_archived IS NULL
                ORDER BY COALESCE(time_viewed, time_updated) DESC, time_updated DESC
                LIMIT ?
                """,
                (max(1, min(50, int(limit))),),
            )
            out = []
            for sid, title, directory, tv, tu in cur.fetchall():
                sid_s = str(sid or "").strip()
                if not sid_s:
                    continue
                label = str(title or "").strip() or Path(str(directory or "")).name or sid_s[:14]
                out.append({
                    "id": sid_s,
                    "title": label,
                    "directory": str(directory or ""),
                    "time_viewed": int(tv or 0),
                    "time_updated": int(tu or 0),
                })
            return out
        finally:
            conn.close()
    except Exception:
        return []


def get_active_opencode_session() -> dict[str, str | int] | None:
    """Return the exact OpenCode session the user currently has open/active.

    Prioritizes `time_viewed` (the session tab the user is actually looking at in
    OpenCode Desktop) so a background update in another session never hijacks focus.
    A brand-new unviewed session (`time_viewed == 0`) wins only if its `time_updated`
    is strictly newer than the most recently viewed session.
    """
    sessions = list_live_sessions(limit=15)
    if not sessions:
        return None
    viewed = [s for s in sessions if int(s.get("time_viewed") or 0) > 0]
    if viewed:
        viewed.sort(
            key=lambda s: (int(s.get("time_viewed") or 0), int(s.get("time_updated") or 0)),
            reverse=True,
        )
        top_viewed = viewed[0]
        top_tv = int(top_viewed.get("time_viewed") or 0)
        unviewed_newer = [
            s for s in sessions
            if int(s.get("time_viewed") or 0) == 0 and int(s.get("time_updated") or 0) > top_tv
        ]
        if unviewed_newer:
            unviewed_newer.sort(key=lambda s: int(s.get("time_updated") or 0), reverse=True)
            return unviewed_newer[0]
        return top_viewed
    sessions.sort(key=lambda s: int(s.get("time_updated") or 0), reverse=True)
    return sessions[0]


def read_session_tail(session_id: str, limit: int = 4) -> str:
    """Read the last few text snippets from an OpenCode session for mediator context."""
    db = _opencode_db_path()
    if not session_id or not db.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.5)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT m.type, p.data
                FROM session_part p
                JOIN session_message m ON m.id = p.message_id
                WHERE p.session_id = ? AND p.type = 'text'
                ORDER BY p.time_created DESC
                LIMIT ?
                """,
                (session_id, max(1, min(10, int(limit)))),
            )
            rows = cur.fetchall()
            lines: list[str] = []
            for role, raw in reversed(rows):
                try:
                    d = json.loads(raw) if isinstance(raw, str) else {}
                    txt = str(d.get("text") or "").strip()
                except Exception:
                    txt = ""
                if txt:
                    lines.append(f"{role}: {txt[:220]}")
            return "\n".join(lines)
        finally:
            conn.close()
    except Exception:
        return ""


def _find_existing_jarvis_session() -> str | None:
    """Look up an existing 'JARVIS RK 800' session on the live OpenCode service."""
    svc = _live_service()
    if not svc:
        return None
    base, headers = svc
    try:
        req = urllib.request.Request(f"{base}/api/session", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        items = payload.get("data", payload) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("title") or "").strip() == SESSION_TITLE and item.get("id"):
                return str(item["id"]).strip()
    except Exception:
        return None
    return None


def _delete_session_sync(exe: str, sid: str) -> None:
    """Synchronously remove an ephemeral test session so zero stray sessions leak."""
    if not sid:
        return
    svc = _live_service()
    if svc:
        base, headers = svc
        try:
            req = urllib.request.Request(
                f"{base}/api/session/{sid}", headers=headers, method="DELETE"
            )
            with urllib.request.urlopen(req, timeout=5.0):
                return
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
        except Exception:
            pass
    if not exe:
        return
    try:
        subprocess.run(
            [exe, "session", "delete", sid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except Exception:
        pass


class OpenCodeBrain:
    """A free OpenCode model (or pool of free models) pinned to one persistent Jarvis session."""

    source = "opencode"
    event_name = "brain_opencode"
    model_key = "mimo_model"
    model_default = "opencode/nemotron-3.5-lightning-free"
    models_list_key: str | None = None
    timeout_key = "mimo_timeout"
    timeout_default = 25.0
    cooldown_key = "mimo_cooldown"
    cooldown_default = 300.0

    def __init__(self, cfg: dict, log: rklog.ActionLog | None = None):
        self.cfg = cfg
        self.log = log
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._disabled_until = 0.0
        self._last_error: str | None = None
        self._quota_retry_in = 0.0
        self._model_cooldowns: dict[str, float] = {}
        self._active_model: str = self.model

    # ------------------------------------------------------------------
    @property
    def agent(self) -> str:
        return str(self.cfg.get("brain", {}).get("opencode_agent") or AGENT)

    @property
    def model(self) -> str:
        return str(
            self.cfg.get("brain", {}).get(self.model_key, self.model_default)
        )

    def candidate_models(self) -> list[str]:
        """Return ordered list of free models to try for this provider."""
        brain = self.cfg.get("brain", {})
        models: list[str] = []
        if self.models_list_key:
            raw = brain.get(self.models_list_key)
            if isinstance(raw, list) and raw:
                models.extend(str(m).strip() for m in raw if str(m).strip())
        primary = self.model.strip()
        if primary and primary not in models:
            models.insert(0, primary)
        return models or [self.model_default]

    def _is_ephemeral(self) -> bool:
        return bool(self.cfg.get("brain", {}).get("opencode_ephemeral", False))

    def _auto_approve(self) -> bool:
        return bool(self.cfg.get("brain", {}).get("opencode_auto_approve", True))

    def _follow_active(self) -> bool:
        return bool(self.cfg.get("brain", {}).get("opencode_follow_active", False))

    def _pinned_session(self) -> str | None:
        if self._is_ephemeral():
            return None
        # Auto-follow whichever session the user currently has open in OpenCode!
        if self._follow_active():
            active = get_active_opencode_session()
            if active and active.get("id"):
                return str(active["id"])
        cfg_sid = str(self.cfg.get("brain", {}).get("opencode_session_id") or "").strip()
        if cfg_sid:
            return cfg_sid
        shared = load_shared_session_id()
        if shared:
            return shared
        existing = _find_existing_jarvis_session()
        if existing:
            save_shared_session_id(existing)
            return existing
        return None

    def reset_cooldowns(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._disabled_until = 0.0
            self._last_error = None
            self._quota_retry_in = 0.0
            self._model_cooldowns.clear()

    @staticmethod
    def exe() -> str | None:
        """Locate the real OpenCode CLI binary (never the GUI `/usr/bin/opencode` binary)."""
        # 1. Prefer the matching OpenCode Desktop bundled `opencode-cli` (v2.6.4+)
        rune_cli_root = Path.home() / ".local/share/rune-opencode.stable/cli"
        if rune_cli_root.is_dir():
            candidates = sorted(
                (p for p in rune_cli_root.glob("*/opencode-cli") if p.is_file() and os.access(p, os.X_OK)),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                return str(candidates[0])
        # 2. Standalone OpenCode CLI install (`~/.opencode/bin/opencode`)
        local = Path.home() / ".opencode/bin/opencode"
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
        # 3. PATH lookup, explicitly skipping `/usr/bin/opencode` (the Rune GUI executable)
        which = shutil.which("opencode-cli") or shutil.which("opencode")
        if which and os.path.realpath(which) != "/usr/bin/opencode":
            return which
        return None

    def enabled(self) -> bool:
        return bool(self.cfg.get("brain", {}).get("online_enabled", True)) and self.exe() is not None

    def _expire_cooldown(self) -> None:
        now = time.monotonic()
        if self._disabled_until and now >= self._disabled_until:
            self._disabled_until = 0.0
            self._consecutive_failures = 0
            self._quota_retry_in = 0.0
        expired = [m for m, until in self._model_cooldowns.items() if now >= until]
        for m in expired:
            self._model_cooldowns.pop(m, None)

    def tripped(self) -> bool:
        self._expire_cooldown()
        return time.monotonic() < self._disabled_until

    def status(self) -> dict:
        self._expire_cooldown()
        return {
            "enabled": self.enabled(),
            "tripped": self.tripped(),
            "retry_in": max(0, round(self._disabled_until - time.monotonic())),
            "model": self._active_model or self.model,
            "models": self.candidate_models(),
            "agent": self.agent,
            "session_pinned": bool(self._pinned_session()),
            "session_id": self._pinned_session(),
            "failures": self._consecutive_failures,
            "error": self._last_error,
            "quota_retry_in": round(self._quota_retry_in),
        }

    def _record_failure(self, error: str | None = None, retry_after: float = 0.0) -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._last_error = scrub(error, max_len=800) if error else self._last_error
            if retry_after:
                self._quota_retry_in = retry_after
            if self._consecutive_failures >= 2:
                cooldown = float(
                    self.cfg.get("brain", {}).get(self.cooldown_key, self.cooldown_default)
                )
                self._disabled_until = time.monotonic() + cooldown

    def _record_success(self, model_used: str | None = None) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._disabled_until = 0.0
            self._last_error = None
            self._quota_retry_in = 0.0
            if model_used:
                self._active_model = model_used
                self._model_cooldowns.pop(model_used, None)

    # ------------------------------------------------------------------
    def _ask_model(
        self,
        exe: str,
        model_name: str,
        prompt: str,
        *,
        session_id: str | None,
        session_dir: str | None = None,
        timeout: float,
        cancel: threading.Event | None,
        on_partial: Callable[[str], None] | None,
    ) -> tuple[Reply, float, str | None]:
        argv = [exe, "run", "--agent", self.agent, "--format", "json", "--model", model_name]
        if self._auto_approve():
            argv.append("--auto")
        if session_id:
            argv += ["--session", session_id]
        elif not self._is_ephemeral():
            argv += ["--title", SESSION_TITLE]
        argv.append(prompt)

        started = time.monotonic()
        last_activity = [started]
        had_tool_use = [False]
        max_total_timeout = max(timeout, 180.0)
        first = 0.0
        chunks: list[str] = []
        error_detail: str | None = None
        retry_after = 0.0
        seen_sid: str | None = session_id
        timed_out = threading.Event()
        proc: subprocess.Popen | None = None
        run_cwd = session_dir if (session_dir and os.path.isdir(session_dir)) else None

        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=run_cwd,
                start_new_session=True,
                env={**os.environ, "NO_COLOR": "1"},
            )
        except OSError as exc:
            return Reply(ok=False, source=self.source, error=scrub(str(exc), max_len=400)), 0.0, seen_sid

        assert proc.stdout is not None
        stderr_chunks: list[str] = []

        def drain_stderr() -> None:
            if not proc or not proc.stderr:
                return
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
                    if sum(len(c) for c in stderr_chunks) > 4096:
                        del stderr_chunks[:-2]
            except Exception:
                pass

        stderr_thread = threading.Thread(
            target=drain_stderr, daemon=True, name=f"{self.source}-stderr"
        )
        stderr_thread.start()

        def watchdog() -> None:
            while proc and proc.poll() is None:
                if cancel is not None and cancel.is_set():
                    _kill(proc)
                    return
                now_t = time.monotonic()
                # Fast-fail if stalled with no events, but allow active MCP/Browse/Skill
                # tool workflows up to max_total_timeout while events keep streaming.
                idle_limit = max(timeout, 35.0) if had_tool_use[0] else timeout
                if (now_t - last_activity[0] > idle_limit) or (now_t - started > max_total_timeout):
                    timed_out.set()
                    _kill(proc)
                    return
                time.sleep(0.1)

        threading.Thread(target=watchdog, daemon=True, name=f"{self.source}-watchdog").start()

        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                last_activity[0] = time.monotonic()
                if event.get("type") in ("tool_use", "step_start", "step_finish"):
                    had_tool_use[0] = True
                sid = event.get("sessionID")
                if sid and not seen_sid:
                    seen_sid = str(sid)
                if event.get("type") == "error":
                    info = event.get("error") or {}
                    kind = str(info.get("type") or "provider_error")
                    message = scrub(info.get("message") or "unknown provider error", max_len=500)
                    error_detail = f"{kind}: {message}"
                    try:
                        retry_after = float(info.get("retryAfterMs") or 0) / 1000.0
                    except (TypeError, ValueError):
                        retry_after = 0.0
                    continue
                if event.get("type") != "text":
                    continue
                piece = (event.get("part") or {}).get("text") or ""
                if not piece:
                    continue
                if not chunks:
                    first = time.monotonic() - started
                chunks.append(piece)
                if on_partial:
                    try:
                        on_partial(piece)
                    except Exception:
                        pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill(proc)
            stderr_thread.join(timeout=1.0)
        except Exception as exc:  # pragma: no cover - defensive
            _kill(proc)
            return Reply(
                ok=False, source=self.source,
                error=f"{type(exc).__name__}: {scrub(str(exc), max_len=400)}",
            ), 0.0, seen_sid
        finally:
            if seen_sid and self._is_ephemeral():
                _delete_session_sync(exe, seen_sid)

        elapsed = time.monotonic() - started
        from ..mediator import strip_thinking
        text = strip_thinking("".join(chunks)).strip()

        if cancel is not None and cancel.is_set():
            return Reply(ok=False, source=self.source, error="cancelled",
                         latency_total=elapsed), 0.0, seen_sid

        if not text:
            err = error_detail or (f"timeout after {timeout:.0f}s" if timed_out.is_set() else "empty response")
            if retry_after:
                err += f" (quota resets in ~{retry_after / 3600:.1f}h)"
            if not error_detail and stderr_chunks:
                tail = scrub("".join(stderr_chunks)[-400:], max_len=400).strip()
                if tail:
                    err = f"{err}: {tail}"
            return Reply(ok=False, source=self.source, error=err, latency_total=elapsed), retry_after, seen_sid

        return Reply(
            text=text, ok=True, source=self.source,
            latency_total=elapsed, latency_first=first or elapsed,
            extra={"model": model_name, "session_id": seen_sid},
        ), 0.0, seen_sid

    # ------------------------------------------------------------------
    def ask(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        cancel: threading.Event | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> Reply:
        exe = self.exe()
        if not exe:
            return Reply(ok=False, source=self.source, error="opencode CLI not found")
        if not self.enabled():
            return Reply(ok=False, source=self.source, error="online processing disabled")
        if self.tripped():
            return Reply(ok=False, source=self.source, error="model cooling down after failures")

        total_timeout = float(
            timeout or self.cfg.get("brain", {}).get(self.timeout_key, self.timeout_default)
        )
        cooldown_s = float(
            self.cfg.get("brain", {}).get(self.cooldown_key, self.cooldown_default)
        )

        self._expire_cooldown()
        now = time.monotonic()
        candidates = [
            m for m in self.candidate_models()
            if now >= self._model_cooldowns.get(m, 0.0)
        ] or self.candidate_models()[:1]

        pinned_sid = self._pinned_session()
        active_dir: str | None = None
        if pinned_sid:
            active_meta = get_active_opencode_session()
            if active_meta and str(active_meta.get("id") or "") == pinned_sid:
                d = str(active_meta.get("directory") or "").strip()
                if d and os.path.isdir(d):
                    active_dir = d
        errors: list[str] = []
        last_retry_after = 0.0

        for idx, model_name in enumerate(candidates):
            if cancel is not None and cancel.is_set():
                return Reply(ok=False, source=self.source, error="cancelled")
            per_timeout = min(total_timeout, 25.0 if len(candidates) > 1 else total_timeout)
            reply, retry_after, seen_sid = self._ask_model(
                exe, model_name, prompt,
                session_id=pinned_sid,
                session_dir=active_dir,
                timeout=per_timeout, cancel=cancel, on_partial=on_partial,
            )

            # Self-heal if the pinned session was manually deleted in OpenCode Desktop
            if not reply.ok and pinned_sid and reply.error and "not found" in reply.error.lower() and "session" in reply.error.lower():
                recovered = _find_existing_jarvis_session()
                if recovered and recovered != pinned_sid:
                    save_shared_session_id(recovered)
                    pinned_sid = recovered
                else:
                    save_shared_session_id(None)
                    pinned_sid = None
                reply, retry_after, seen_sid = self._ask_model(
                    exe, model_name, prompt,
                    session_id=pinned_sid,
                    timeout=per_timeout, cancel=cancel, on_partial=on_partial,
                )

            if reply.ok and reply.text.strip():
                if seen_sid and not self._is_ephemeral() and seen_sid != pinned_sid:
                    save_shared_session_id(seen_sid)
                self._record_success(model_name)
                if self.log:
                    self.log.write(
                        self.event_name, category="brain", result="ok", source=self.source,
                        params={"chars": len(reply.text), "model": model_name},
                        verified=f"{reply.latency_total:.2f}s",
                    )
                return reply

            err = reply.error or "failed"
            errors.append(f"{model_name}: {err}")
            if retry_after:
                last_retry_after = retry_after
            self._model_cooldowns[model_name] = time.monotonic() + (
                min(max(cooldown_s, retry_after), 3600.0) if retry_after else cooldown_s
            )
            if self.log:
                self.log.write(
                    self.event_name, category="brain", result="fail",
                    error=f"{model_name}: {err}", source=self.source,
                )
            if idx >= 2:
                break

        combined = "; ".join(errors) or "no free opencode model answered"
        self._record_failure(combined, last_retry_after)
        return Reply(ok=False, source=self.source, error=combined)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
