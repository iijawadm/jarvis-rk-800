"""Jarvis RK 800 engine: wake -> listen -> understand -> act -> speak.

Runs as a user-level process. Owns every child process it starts and kills them
on shutdown. Exposes a private Unix-socket IPC to the UI and the CLI.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Keep OpenBLAS / ONNX / Kaldi from spawning 16 spin-wait threads while idle.
for _env_key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_env_key, "1")

from .. import config as rkconfig
from .. import ipc, paths
from .. import logging as rklog
from . import capture, conversation, desktop_engines, deterministic, heartbeat, memory, phone_caller, safety, stt, tts
from .actions import apps, browser, desktop, desktop_agent, files, images, screen, system
from .router import Router
from .tools import ToolExecutor
from .wake import WakeDetector

STATE_HZ = 20


@dataclass
class State:
    state: str = "idle"
    text: str = ""
    detail: str = ""
    rms: float = 0.0
    capture: bool = False
    source: str = ""
    lang: str = "en"
    online: bool = True
    local: bool = True
    paused: bool = False
    ts: float = field(default_factory=time.time)

    def as_msg(self) -> dict:
        return {
            "type": "state", "state": self.state, "text": self.text,
            "detail": self.detail, "rms": round(self.rms, 3),
            "capture": self.capture, "source": self.source, "lang": self.lang,
            "online": self.online, "local": self.local, "paused": self.paused,
            "ts": self.ts,
        }


class Engine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.log = rklog.ActionLog(paths.ACTION_LOG)
        self.memory = memory.Memory()
        self.state = State()
        self._state_lock = threading.Lock()
        self._jobs: queue.Queue = queue.Queue(maxsize=16)
        self._cancel = threading.Event()
        self._turn_cancel = threading.Event()
        self._active_stream: tts.StreamSession | None = None
        self._stop = threading.Event()

        self.speaker = tts.Speaker(cfg, on_rms=self._on_rms)
        save_conversations = bool(
            cfg.get("privacy", {}).get("save_conversations", True)
        )
        self.conversation = conversation.ConversationStore(save_conversations)
        self.tool_executor = ToolExecutor(
            on_image=lambda p, pr: self.server.broadcast({"type": "image", "path": p, "prompt": pr}),
            log=self.log,
        )
        self.router = Router(
            cfg, self.log, memory=self.memory, conversation=self.conversation,
            tool_executor=self.tool_executor,
        )
        self.confirmer = safety.Confirmer(
            timeout=float(cfg["safety"].get("confirm_timeout", 30)),
            on_request=self._on_confirm_request,
        )
        self.timers = system.TimerRegistry(on_fire=self._on_timer)
        self.heartbeat = heartbeat.HeartbeatRunner(
            cfg, self.router, on_result=self._on_heartbeat_result, log=self.log
        )
        self.server = ipc.Server(str(paths.socket_path()), on_message=self._on_message)
        self.wake: WakeDetector | None = None
        self._wake_paused = False
        self._live_mode = False
        self._last_ack: dict[str, str] = {}
        self._last_relay: dict = {}
        self._engine_install_lock = threading.Lock()
        self._engine_install_state: dict[str, Any] = {
            "running": False,
            "engine": "",
            "step": "",
            "percent": 0,
            "result_ok": None,
            "message": "",
            "log": [],
            "started_at": 0.0,
            "finished_at": 0.0,
            "engines": None,
        }

    # ==================================================================
    # state helpers
    # ==================================================================
    def _set_state(self, state: str | None = None, text: str | None = None,
                   detail: str | None = None, *, capture: bool | None = None,
                   source: str | None = None, rms: float | None = None) -> None:
        with self._state_lock:
            if state is not None:
                self.state.state = state
            if text is not None:
                self.state.text = text
            if detail is not None:
                self.state.detail = detail
            if capture is not None:
                self.state.capture = capture
            if source is not None:
                self.state.source = source
            if rms is not None:
                self.state.rms = rms
            self.state.ts = time.time()
        # Real-time sync with Hyper Agent Office 3D studio (fire-and-forget, zero blocking)
        if state in ("listening", "thinking", "speaking", "idle"):
            mapped = "replying" if state == "speaking" else state
            link_to = "opencode-dev" if state in ("thinking", "speaking") else None
            payload = {
                "agent_id": "jarvis",
                "state": mapped,
                "label": (text or mapped.title())[:80] if state != "idle" else "",
                "link_to": link_to,
                "source": "Jarvis RK800 Desktop",
            }
            def _push_office(p=payload):
                try:
                    import json as _j, urllib.request as _ur
                    req = _ur.Request(
                        "http://127.0.0.1:3030/api/events/activity",
                        data=_j.dumps(p, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    _ur.urlopen(req, timeout=0.35).read()
                except Exception:
                    pass
            threading.Thread(target=_push_office, daemon=True).start()

    def _on_rms(self, value: float) -> None:
        with self._state_lock:
            self.state.rms = max(0.0, min(1.0, value))
            self.state.ts = time.time()

    def snapshot(self) -> dict:
        with self._state_lock:
            self.state.online = self.router.online_ready()
            self.state.local = bool(self.cfg.get("brain", {}).get("fallback_enabled", True))
            msg = self.state.as_msg()
        msg["type"] = "status"
        msg["router"] = self.router.status()
        msg["tts"] = self.speaker.status()
        msg["wake"] = self.wake.status if self.wake else "off"
        msg["live_mode"] = self._live_mode
        msg["stt_provider"] = str(self.cfg.get("voice", {}).get("stt_provider", "groq"))
        msg["desktop_engine"] = desktop_engines.get_active_engine(self.cfg)
        msg["opencode_session"] = self.router.active_session_info()
        msg["decision"] = self.router.decision.status()
        msg["last_relay"] = dict(self._last_relay)
        msg["timers"] = self.timers.list()
        msg["heartbeat"] = self.heartbeat.status()
        msg["version"] = "5.1.0"
        return msg

    def _broadcast_state(self) -> None:
        with self._state_lock:
            msg = self.state.as_msg()
        self.server.broadcast(msg)

    def _state_loop(self) -> None:
        interval = 1.0 / STATE_HZ
        while not self._stop.is_set():
            self._broadcast_state()
            time.sleep(interval)

    # ==================================================================
    # IPC
    # ==================================================================
    def _on_message(self, msg: dict, client: ipc.Client) -> None:
        cmd = str(msg.get("cmd") or "").lower()
        if cmd == "ping":
            client.send({"type": "pong", "ok": True, "ts": time.time()})
        elif cmd == "status":
            client.send(self.snapshot())
        elif cmd == "talk":
            if self._wake_paused:
                self._wake_paused = False
                with self._state_lock:
                    self.state.paused = False
            client.send({"type": "ack", "ok": True, "what": "talk"})
            with self._state_lock:
                busy_now = self.state.state in ("listening", "speaking", "thinking")
            if not busy_now:
                self._spawn(self._listen_and_respond, False, None)
        elif cmd == "live_start":
            if self._wake_paused:
                self._wake_paused = False
                with self._state_lock:
                    self.state.paused = False
            self._live_mode = True
            client.send({"type": "ack", "ok": True, "what": "live_start", "live_mode": True})
            with self._state_lock:
                busy_now = self.state.state in ("listening", "speaking", "thinking")
            if not busy_now:
                self._spawn(self._listen_and_respond, False, True)
        elif cmd == "live_stop":
            self._live_mode = False
            self.stop_everything(pause_wake=False)
            client.send({"type": "ack", "ok": True, "what": "live_stop", "live_mode": False})
        elif cmd == "live_toggle":
            if self._live_mode:
                self._live_mode = False
                self.stop_everything(pause_wake=False)
                client.send({"type": "ack", "ok": True, "what": "live_stop", "live_mode": False})
            else:
                if self._wake_paused:
                    self._wake_paused = False
                    with self._state_lock:
                        self.state.paused = False
                self._live_mode = True
                client.send({"type": "ack", "ok": True, "what": "live_start", "live_mode": True})
                self._spawn(self._listen_and_respond, False, True)
        elif cmd == "ask":
            text = str(msg.get("text") or "").strip()
            if text:
                client.send({"type": "ack", "ok": True, "what": "ask"})
                self._spawn(lambda: self._handle_text(text, source="typed"))
            else:
                client.send({"type": "error", "error": "empty question"})
        elif cmd == "stop":
            self.stop_everything(pause_wake=True)
            client.send({"type": "ack", "ok": True, "what": "stop"})
        elif cmd == "pause":
            self.pause()
        elif cmd == "resume":
            self.resume()
        elif cmd == "confirm":
            ok = bool(msg.get("ok"))
            self.confirmer.resolve(ok)
        elif cmd == "set":
            self._apply_setting(msg)
        elif cmd == "reload":
            self._reload_config()
        elif cmd == "say":
            text = str(msg.get("text") or "")
            lang = str(msg.get("lang") or "en")
            client.send({"type": "ack", "ok": True, "what": "say"})
            self._spawn(lambda: self._speak(text, lang))
        elif cmd == "shutdown":
            client.send({"type": "ack", "ok": True, "what": "shutdown"})
            self.shutdown()
        elif cmd == "timers":
            client.send({"type": "timers", "items": self.timers.list()})
        elif cmd == "sessions":
            from .brains import opencode as oc_brain

            client.send({
                "type": "sessions",
                "active": self.router.active_session_info(),
                "items": oc_brain.list_live_sessions(limit=20),
            })
        elif cmd == "select_session":
            follow = bool(msg.get("follow_active", False))
            sid = str(msg.get("session_id") or "").strip()
            self.cfg.setdefault("brain", {})["opencode_follow_active"] = follow
            self.cfg.setdefault("brain", {})["opencode_session_id"] = "" if follow else sid
            rkconfig.save(self.cfg)
            info = self.router.active_session_info()
            client.send({"type": "session_selected", "ok": True, "active": info})
            self.server.broadcast({"type": "session_selected", "active": info})
        elif cmd == "desktop_engines_status":
            st = desktop_engines.get_engines_status(self.cfg)
            client.send({"type": "desktop_engines_status", **st})
        elif cmd == "set_desktop_engine":
            target_engine = str(msg.get("engine") or "").strip().lower()
            res = desktop_engines.set_active_engine(target_engine, cfg=self.cfg)
            client.send({"type": "set_desktop_engine", **res})
            if res.get("ok"):
                self.server.broadcast({
                    "type": "desktop_engine_changed",
                    "engine": res["engine"],
                    "opencode_synced": bool(res.get("opencode_synced")),
                })
        elif cmd == "install_desktop_engine":
            target_engine = str(msg.get("engine") or "").strip().lower()
            self._start_desktop_engine_install(target_engine, client)
        elif cmd == "install_desktop_engine_status":
            with self._engine_install_lock:
                snap = dict(self._engine_install_state)
                snap["log"] = list(snap.get("log") or [])
            client.send({"type": "install_desktop_engine_status", "ok": True, **snap})
        elif cmd == "decision_status":
            client.send({"type": "decision_status", "ok": True, **self.router.decision.status()})
        elif cmd == "decision_test":
            sample = str(msg.get("text") or "").strip()
            res = self.router.decision.decide(sample)
            client.send({"type": "decision_test", "ok": True, **res.as_dict()})
        elif cmd == "heartbeat":
            sub = str(msg.get("sub") or "run").lower()
            if sub == "add":
                task_txt = str(msg.get("text") or "").strip()
                ok = self.heartbeat.store.add_task(task_txt)
                client.send({"type": "heartbeat", "ok": ok, "tasks": self.heartbeat.store.pending_tasks()})
            elif sub == "list":
                client.send({"type": "heartbeat", "ok": True, "status": self.heartbeat.status(),
                             "tasks": self.heartbeat.store.pending_tasks()})
            else:
                client.send({"type": "ack", "ok": True, "what": "heartbeat"})
                self._spawn(lambda: self.heartbeat.run_once(reason="ipc"))
        else:
            client.send({"type": "error", "error": f"unknown command: {cmd}"})

    def _spawn(self, fn, *args) -> None:
        """Queue a job on the single worker so requests are serialised, not dropped."""
        try:
            self._jobs.put_nowait((fn, args))
        except queue.Full:
            self.server.broadcast({"type": "busy", "error": "queue full"})

    def _work_loop(self) -> None:
        while not self._stop.is_set():
            try:
                fn, args = self._jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            # each queued request starts with a clean cancel flag; a stop
            # command clears the queue and interrupts the running job.
            self._cancel.clear()
            try:
                fn(*args)
            except Exception as exc:
                self.log.write("engine_task", category="engine", result="fail",
                               error=f"{type(exc).__name__}: {exc}")
                self._set_state("error", "Something went wrong.", str(exc), capture=False)
                time.sleep(0.8)
                self._set_state("idle", "", "", capture=False)
            finally:
                self._jobs.task_done()

    def _drain_jobs(self) -> None:
        while True:
            try:
                self._jobs.get_nowait()
                self._jobs.task_done()
            except queue.Empty:
                return

    def _start_desktop_engine_install(self, target: str, client: ipc.Client) -> None:
        if target not in ("tine", "deskdive", "both"):
            client.send({
                "type": "install_desktop_engine",
                "ok": False,
                "started": False,
                "running": False,
                "engine": target,
                "step": "",
                "error": f"Unknown engine '{target}'. Expected 'tine', 'deskdive', or 'both'.",
            })
            return

        label = {"tine": "Tine", "deskdive": "DeskDive", "both": "Tine & DeskDive"}[target]
        with self._engine_install_lock:
            if self._engine_install_state.get("running"):
                client.send({
                    "type": "install_desktop_engine",
                    "ok": False,
                    "started": False,
                    "running": True,
                    "engine": str(self._engine_install_state.get("engine") or ""),
                    "step": str(self._engine_install_state.get("step") or ""),
                    "error": "Installation already in progress.",
                })
                return
            init_step = f"Starting {label} installation…"
            self._engine_install_state = {
                "running": True,
                "engine": target,
                "step": init_step,
                "percent": 0,
                "result_ok": None,
                "message": "",
                "log": [init_step],
                "started_at": time.time(),
                "finished_at": 0.0,
                "engines": None,
            }

        client.send({
            "type": "install_desktop_engine",
            "ok": True,
            "started": True,
            "running": True,
            "engine": target,
            "step": init_step,
            "error": "",
        })

        def _broadcast_progress() -> None:
            with self._engine_install_lock:
                snap = dict(self._engine_install_state)
                snap["log"] = list(snap.get("log") or [])
            self.server.broadcast({"type": "desktop_engine_install", **snap})

        def _on_progress(step: str, percent: int = 0) -> None:
            with self._engine_install_lock:
                self._engine_install_state["step"] = step
                self._engine_install_state["percent"] = int(max(0, min(100, percent)))
                self._engine_install_state.setdefault("log", []).append(step)
            _broadcast_progress()

        def _worker() -> None:
            try:
                res = desktop_engines.install_engine(target, progress_cb=_on_progress)
                ok = bool(res.get("ok"))
                msg = str(res.get("message") or ("Done." if ok else "Installation failed."))
                engines = res.get("engines")
                log_lines = list(res.get("log") or [])
            except Exception as exc:
                ok = False
                msg = f"Install error: {type(exc).__name__}: {exc}"
                engines = desktop_engines.get_engines_status(self.cfg)
                log_lines = [msg]
            with self._engine_install_lock:
                self._engine_install_state.update({
                    "running": False,
                    "step": msg,
                    "percent": 100 if ok else int(self._engine_install_state.get("percent") or 0),
                    "result_ok": ok,
                    "message": msg,
                    "log": log_lines,
                    "finished_at": time.time(),
                    "engines": engines,
                })
            _broadcast_progress()

        threading.Thread(target=_worker, daemon=True, name=f"install-{target}").start()

    # ==================================================================
    # settings
    # ==================================================================
    def _apply_setting(self, msg: dict) -> None:
        section = str(msg.get("section") or "")
        key = str(msg.get("key") or "")
        value = msg.get("value")
        if section not in self.cfg or key not in self.cfg[section]:
            self.server.broadcast({"type": "error", "error": f"unknown setting {section}.{key}"})
            return
        if section == "app" and key == "desktop_engine":
            res = desktop_engines.set_active_engine(str(value or ""), cfg=self.cfg)
            if res.get("ok"):
                self.server.broadcast({"type": "setting", "section": section, "key": key, "value": res["engine"]})
                self.server.broadcast({
                    "type": "desktop_engine_changed",
                    "engine": res["engine"],
                    "opencode_synced": bool(res.get("opencode_synced")),
                })
            else:
                self.server.broadcast({"type": "error", "error": str(res.get("error") or "invalid desktop_engine")})
            return
        self.cfg[section][key] = value
        if section == "privacy" and key == "save_conversations":
            enabled = bool(value)
            self.conversation.close()
            self.conversation.enabled = enabled
            if enabled:
                self.conversation._open()
        if section == "brain" and key == "history_turns":
            turns = max(0, min(50, int(value)))
            self.router._history = type(self.router._history)(maxlen=max(2, turns * 2))
        if section == "wake" and key == "enabled":
            self._sync_wake_enabled(bool(value))
        if section == "voice":
            self._rebuild_speaker()
        if section == "brain":
            self.router.reset_cooldowns()
        if section == "decision":
            self.router.decision.reload()
        rkconfig.save(self.cfg)
        self.server.broadcast({"type": "setting", "section": section, "key": key, "value": value})

    def _rebuild_speaker(self) -> None:
        old = getattr(self, "speaker", None)
        if old is not None:
            try:
                old.stop()
                old.cleanup()
            except Exception:
                pass
        self.speaker = tts.Speaker(self.cfg, on_rms=self._on_rms)

    def _sync_wake_enabled(self, enabled: bool) -> None:
        if enabled:
            if self.wake is None:
                self.wake = WakeDetector(
                    self.cfg, on_wake=self._on_wake,
                    on_error=lambda m: self.server.broadcast({"type": "wake_error", "error": m}),
                )
                self.wake.start()
            elif not self._wake_paused and not self._live_mode:
                self.wake.resume()
        elif self.wake is not None:
            self.wake.pause()

    def _reload_config(self) -> None:
        old_engine = desktop_engines.get_active_engine(self.cfg)
        cfg, warns = rkconfig.load()
        self.cfg.clear()
        self.cfg.update(cfg)
        new_engine = desktop_engines.get_active_engine(self.cfg)
        if new_engine != old_engine:
            oc_ok, _ = desktop_engines._sync_opencode_jarvis_agent(new_engine)
            self.server.broadcast({
                "type": "desktop_engine_changed",
                "engine": new_engine,
                "opencode_synced": oc_ok,
            })
        self._rebuild_speaker()
        self.router.reset_cooldowns()
        self.router.decision.reload()
        turns = max(0, min(50, int(cfg.get("brain", {}).get("history_turns", 8))))
        self.router._history = type(self.router._history)(maxlen=max(2, turns * 2))
        enabled = bool(cfg.get("privacy", {}).get("save_conversations", True))
        if self.conversation.enabled != enabled:
            self.conversation.close()
            self.conversation.enabled = enabled
            if enabled:
                self.conversation._open()
        self._sync_wake_enabled(bool(cfg.get("wake", {}).get("enabled", True)))
        self.server.broadcast({"type": "reloaded", "warnings": warns})

    # ==================================================================
    # pause / resume / stop
    # ==================================================================
    def pause(self) -> None:
        self._live_mode = False
        self._cancel.set()
        self._turn_cancel.set()
        if self._active_stream is not None:
            self._active_stream.abort()
        self.confirmer.resolve(False)
        self.speaker.stop()
        self._wake_paused = True
        with self._state_lock:
            self.state.paused = True
        if self.wake:
            self.wake.pause()
        self._set_state("paused", "Paused", "", capture=False, rms=0.0)
        self.server.broadcast({"type": "paused"})

    def resume(self) -> None:
        self._wake_paused = False
        self._cancel.clear()
        self._turn_cancel.clear()
        with self._state_lock:
            self.state.paused = False
        if self.wake and self.cfg.get("wake", {}).get("enabled", True):
            self.wake.resume()
        self._set_state("idle", "", "", capture=False, rms=0.0)
        self.server.broadcast({"type": "resumed"})

    def stop_everything(self, *, pause_wake: bool = True) -> None:
        self._live_mode = False
        self._cancel.set()
        self._turn_cancel.set()
        if self._active_stream is not None:
            self._active_stream.abort()
        self.confirmer.resolve(False)
        self._drain_jobs()
        self.speaker.stop()
        if pause_wake:
            # Pressing Stop keeps wake-word silent until user clicks Resume / Talk / Live Talk
            self._wake_paused = True
            with self._state_lock:
                self.state.paused = True
            if self.wake:
                self.wake.pause()
            self._set_state("paused", "", "", capture=False, rms=0.0, source="")
        else:
            self._set_state("idle", "", "", capture=False, rms=0.0, source="")
            if not self._wake_paused and self.wake and self.cfg.get("wake", {}).get("enabled", True):
                self.wake.resume()
        self.log.write("stop", category="control", result="ok", source="user")

    # ==================================================================
    # full-duplex helpers (Fish Audio Live 3 style barge-in & interject)
    # ==================================================================
    @staticmethod
    def _looks_like_browser_request(text: str) -> bool:
        t = (text or "").strip().lower()
        if not t:
            return False
        keywords = (
            "search ", "google ", "youtube", "browser", "vivaldi", "look up", "find online",
            "open tab", "website", "open ", "go to ", "browse ",
            "ابحث", "بحث ", "دور ", "دورلي", "دور لي", "المتصفح", "متصفح", "فيفالدي",
            "يوتيوب", "جوجل", "غوغل", "موقع", "التاب", "صفحة", "شغل فيديو",
        )
        return any(k in t for k in keywords)

    def _interrupt_current_turn(self) -> None:
        """Immediately silence Jarvis and cancel in-flight LLM/TTS on user barge-in (<35ms)."""
        self._turn_cancel.set()
        stream = self._active_stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
        self.speaker.stop()
        self._set_state("listening", "Listening…", "Interrupted", capture=True, rms=0.0, source="live")
        self.server.broadcast({"type": "barge_in", "ts": time.time()})

    def _check_proactive_interject(self, audio_snap, spoken_dur: float) -> str | None:
        """Non-blocking mid-speech check: lets Jarvis cut in when a clear command or long turn is ready."""
        vcfg = self.cfg.get("voice", {})
        if not vcfg.get("duplex_jarvis_interject", True):
            return None
        auto_detect = bool(vcfg.get("auto_detect", True))
        forced_lang = None if auto_detect else vcfg.get("default_language", "en")
        try:
            res = stt.transcribe(
                audio_snap,
                model_name=vcfg.get("stt_model", "small"),
                threads=int(vcfg.get("stt_threads", 6)),
                compute=vcfg.get("stt_compute", "int8"),
                language=forced_lang,
                allowed_languages=list(vcfg.get("languages", ["en", "ar"])),
                provider=str(vcfg.get("stt_provider", "groq")),
                groq_model=str(vcfg.get("stt_groq_model", "whisper-large-v3-turbo")),
            )
        except Exception:
            return None
        txt = (res.get("text") or "").strip()
        if not txt:
            return None
        words = txt.split()
        # 1. Complete deterministic command already spoken -> jump right in!
        if deterministic.parse(txt) is not None and len(words) >= 2:
            return txt
        # 2. Clear browser/search/action command with enough detail -> cut in & start immediately!
        if self._looks_like_browser_request(txt) and len(words) >= 4:
            return txt
        # 3. Direct question or sustained monologue past threshold -> Jarvis chimes in naturally!
        interject_sec = float(vcfg.get("duplex_interject_sec", 5.5))
        if spoken_dur >= interject_sec and len(words) >= 7:
            return txt
        return None

    # ==================================================================
    # voice pipeline (Full-Duplex Live Talk: barge-in + proactive cut-in)
    # ==================================================================
    def _listen_and_respond(self, from_wake: bool = False, live: bool | None = None) -> None:
        if self._wake_paused:
            self.server.broadcast({"type": "paused_hint"})
            return
        self._cancel.clear()
        self._turn_cancel.clear()
        if self.wake:
            self.wake.pause()

        vcfg = self.cfg.get("voice", {})
        if live is None:
            live = bool(vcfg.get("live_conversation", True))
        if live:
            self._live_mode = True

        # Single crisp pre-cached acknowledgement once on wake ("Yes?" / "Listening.")
        if from_wake and vcfg.get("ack_enabled", True) and vcfg.get("speak", True):
            ack_lang = str(vcfg.get("default_language", "en") or "en")
            self._set_state("speaking", "Listening…", "", capture=False, rms=0.0, source="ack")
            self.speaker.play_ack("yes", ack_lang)
            if self._cancel.is_set():
                self._live_mode = False
                self._set_state("idle", "", "", capture=False, rms=0.0)
                if self.wake and not self._wake_paused and self.cfg.get("wake", {}).get("enabled", True):
                    self.wake.resume()
                return
            time.sleep(0.10)

        use_aec = bool(vcfg.get("aec_enabled", True))
        barge_in_enabled = bool(vcfg.get("duplex_barge_in", True))
        interject_enabled = bool(vcfg.get("duplex_jarvis_interject", False))
        barge_thresh = float(vcfg.get("duplex_barge_in_threshold", 420.0))
        interject_sec = float(vcfg.get("duplex_interject_sec", 8.0))

        hub: capture.DuplexAudioHub | None = None
        seed_frames: list = []

        try:
            if self._live_mode:
                try:
                    hub = capture.DuplexAudioHub(
                        vcfg.get("mic_source", ""),
                        use_aec=use_aec,
                        barge_in_threshold=barge_thresh,
                        on_level=self._on_rms,
                    ).start()
                    self.log.write(
                        "duplex_start", category="voice", result="ok",
                        params={"aec": hub.aec_active, "target": hub.target or "default"},
                    )
                except capture.CaptureError as exc:
                    self._live_mode = False
                    self._fail(f"Microphone unavailable: {exc}")
                    return

            while not self._stop.is_set() and not self._cancel.is_set() and not self._wake_paused:
                is_live = bool(self._live_mode)
                aec_tag = " · AEC" if (hub and hub.aec_active) else ""
                label = f"Live duplex{aec_tag}…" if is_live else "Listening…"
                self._set_state("listening", label, "", capture=True, rms=0.0, source="live" if is_live else "")

                try:
                    max_sec = max(60.0, float(vcfg.get("listen_timeout", 120.0)))
                    if hub is not None and is_live:
                        sil_ms = int(vcfg.get("live_silence_ms", 850))
                        audio, stats = hub.collect_utterance(
                            seed_frames=seed_frames or None,
                            max_seconds=max_sec,
                            silence_ms=sil_ms,
                            start_timeout=None,
                            cancel=self._cancel,
                            on_mid_speech_check=self._check_proactive_interject if interject_enabled else None,
                            interject_after_sec=interject_sec,
                        )
                        seed_frames = []
                    else:
                        sil_ms = int(vcfg.get("silence_ms", 700))
                        mic_target, _ = capture.resolve_mic_source(vcfg.get("mic_source", ""), use_aec=use_aec)
                        with capture.CaptureStream(mic_target) as stream:
                            audio, stats = capture.record_utterance(
                                stream,
                                max_seconds=max_sec,
                                silence_ms=sil_ms,
                                start_timeout=None if is_live else 8.0,
                                on_frame=lambda f: self._on_rms(capture.level(f)),
                                cancel=self._cancel,
                            )
                except capture.CaptureError as exc:
                    self._live_mode = False
                    self._fail(f"Microphone unavailable: {exc}")
                    return

                if self._cancel.is_set() or self._wake_paused:
                    self._live_mode = False
                    self._set_state("idle", "", "", capture=False, rms=0.0)
                    return

                if not stats.get("spoke") or audio.size < 0.22 * capture.RATE:
                    if self._live_mode:
                        continue
                    self._set_state("idle", "", "", capture=False)
                    self.server.broadcast({"type": "transcript", "role": "system",
                                           "text": "I didn't catch that."})
                    return

                # If Jarvis proactively cut in on the user, we already have the verified transcript!
                was_interjected = bool(stats.get("interjected") and stats.get("interject_text"))
                if was_interjected:
                    text = str(stats["interject_text"]).strip()
                    lang = deterministic._lang(text)
                    self.server.broadcast({"type": "interject", "text": text, "lang": lang})
                    if vcfg.get("ack_enabled", True) and vcfg.get("speak", True):
                        self._set_state("speaking", "Jumping in…", "", capture=False, rms=0.0, source="interject")
                        self.speaker.play_ack("cutting_in", lang)
                else:
                    self._set_state("thinking", "Thinking…", "", capture=False, rms=0.0)
                    auto_detect = bool(vcfg.get("auto_detect", True))
                    forced_lang = None if auto_detect else vcfg.get("default_language", "en")
                    result = stt.transcribe(
                        audio,
                        model_name=vcfg.get("stt_model", "small"),
                        threads=int(vcfg.get("stt_threads", 6)),
                        compute=vcfg.get("stt_compute", "int8"),
                        language=forced_lang,
                        allowed_languages=list(vcfg.get("languages", ["en", "ar"])),
                        provider=str(vcfg.get("stt_provider", "groq")),
                        groq_model=str(vcfg.get("stt_groq_model", "whisper-large-v3-turbo")),
                    )
                    text = (result.get("text") or "").strip()
                    self.log.write("stt", category="voice", result="ok" if text else "empty",
                                   params={"seconds": result.get("audio_seconds"), "provider": result.get("provider")},
                                   verified=f"{result.get('seconds')}s", source=str(result.get("provider") or "local"))
                    lang = result.get("lang") or vcfg.get("default_language", "en")

                if not text:
                    if self._live_mode:
                        continue
                    self._set_state("idle", "", "", capture=False)
                    self.server.broadcast({"type": "transcript", "role": "system",
                                           "text": "I heard nothing intelligible."})
                    return

                # Allow natural spoken exit from Live Talk mode
                low = text.lower().strip(" .!?,؟")
                if self._live_mode and low in {
                    "exit live", "stop live", "end conversation", "goodbye", "bye", "bye jarvis",
                    "خلاص", "انتهى", "مع السلامة", "توقف عن الاستماع",
                }:
                    self._live_mode = False
                    self.server.broadcast({"type": "transcript", "role": "user", "text": text})
                    bye_msg = "حسناً، أوقفت المحادثة المباشرة." if deterministic._lang(text) == "ar" else "Okay, exiting live talk."
                    self.server.broadcast({"type": "transcript", "role": "assistant", "text": bye_msg, "source": "deterministic"})
                    self._speak(bye_msg, deterministic._lang(text))
                    self._set_state("idle", "", "", capture=False, rms=0.0)
                    return

                self.server.broadcast({"type": "transcript", "role": "user", "text": text, "lang": lang})

                # Run turn with live full-duplex barge-in monitoring so user can cut Jarvis off mid-sentence!
                self._turn_cancel.clear()
                barge_ev: threading.Event | None = None
                if hub is not None and is_live and barge_in_enabled:
                    barge_ev = hub.arm_barge_in(
                        on_barge_in=self._interrupt_current_turn,
                        speaker_active=lambda: self.speaker.is_speaking,
                        grace_sec=0.65,
                    )

                self._handle_text(text, source="voice", lang=lang, turn_cancel=self._turn_cancel)

                if hub is not None and barge_ev is not None:
                    captured_seed = hub.disarm_barge_in()
                    if barge_ev.is_set() and not self._cancel.is_set():
                        seed_frames = captured_seed
                        continue  # jump immediately into capturing the user's interruption!

                if not self._live_mode or self._cancel.is_set() or self._wake_paused:
                    return
                # Tiny settle only when hardware WebRTC AEC is NOT active
                if not (hub and hub.aec_active):
                    time.sleep(0.28)
        finally:
            if hub is not None:
                hub.close()
            self._last_listen_end = time.monotonic()
            if self.wake and not self._wake_paused and self.cfg.get("wake", {}).get("enabled", True):
                self.wake.resume()

    def _handle_text(
        self,
        text: str,
        source: str = "typed",
        lang: str | None = None,
        turn_cancel: threading.Event | None = None,
    ) -> None:
        cancel_ev = turn_cancel or self._cancel
        if not lang:
            lang = deterministic._lang(text) if self.cfg["voice"].get("auto_detect", True) else self.cfg["voice"].get("default_language", "en")
        intent = deterministic.parse(text)

        # Pure Mediator Mode (like Gemini Live): when OpenCode is online, ONLY
        # direct voice-transport controls stay local; EVERY app launch ("open vivaldi"),
        # browser/YouTube task, and question is written straight into OpenCode so
        # OpenCode (via DeskDive) executes it and Jarvis speaks ONLY OpenCode's reply!
        local_voice_controls = {
            "stop", "pause", "resume", "mute", "unmute",
            "volume_up", "volume_down", "volume_set",
        }
        if intent is not None and intent.name not in local_voice_controls and self.router.online_ready():
            intent = None

        if intent is not None:
            if intent.name == "stop":
                self.stop_everything()
                msg = "توقفت." if intent.lang == "ar" else "Stopped."
                self.server.broadcast({"type": "transcript", "role": "assistant",
                                       "text": msg, "source": "deterministic"})
                return
            if intent.name == "pause":
                self.pause()
                msg = "تم الإيقاف المؤقت." if intent.lang == "ar" else "Paused."
                self.server.broadcast({"type": "transcript", "role": "assistant",
                                       "text": msg, "source": "deterministic"})
                return
            if intent.name == "resume":
                self.resume()
                msg = "تم الاستئناف." if intent.lang == "ar" else "Resumed."
                self.server.broadcast({"type": "transcript", "role": "assistant",
                                       "text": msg, "source": "deterministic"})
                self._speak(msg, intent.lang if intent.lang in ("en", "ar") else lang, cancel=cancel_ev)
                return

            ok, message = self._execute(intent)
            self.server.broadcast({"type": "transcript", "role": "assistant",
                                   "text": message, "source": "deterministic"})
            self._set_state("speaking" if ok else "error", message, "",
                            capture=False, source="deterministic")
            self._speak(message, intent.lang if intent.lang in ("en", "ar") else lang, cancel=cancel_ev)
            self._set_state("idle", "", "", capture=False, source="")
            return

        # System-1 Laya Decision Engine: classify route, brain tier & high-risk gate
        decision = self.router.decision.decide(text)
        self.log.write(
            "laya_decision",
            category="decision",
            result="ok",
            params=decision.as_dict(),
            source=decision.engine,
        )
        if decision.needs_confirm and self.cfg.get("safety", {}).get("confirm_high_risk", True):
            approved = self.confirmer.require(
                "high_risk_request",
                {"request": text[:100], "risk": round(decision.risk_prob, 2)},
            )
            if not approved:
                cancel_msg = "تم الإلغاء بناءً على طلبك." if lang == "ar" else "Cancelled."
                self.log.write(
                    "high_risk_request",
                    category="safety",
                    result="denied",
                    params={"request": text[:100], "risk": round(decision.risk_prob, 2)},
                    source=decision.engine,
                )
                self.server.broadcast({"type": "transcript", "role": "assistant", "text": cancel_msg, "source": "safety"})
                self._speak(cancel_msg, lang, cancel=cancel_ev)
                self._set_state("idle", "", "", capture=False, source="")
                return

        # Clean single-voice status while VoiceMediator prepares the instant spoken ack
        self._set_state("thinking", "Relaying…", f"{decision.route} ({decision.route_confidence:.0%})", capture=False, rms=0.0)

        def _on_ack(ack_text: str) -> None:
            if not ack_text or cancel_ev.is_set() or self._cancel.is_set():
                return
            self._set_state("speaking", ack_text, "Relaying to OpenCode…", capture=False, rms=0.0)
            if self.cfg["voice"].get("speak", True):
                threading.Thread(
                    target=lambda: self._speak(ack_text, lang, cancel=cancel_ev),
                    daemon=True,
                    name="mediator-ack-tts",
                ).start()

        def _on_relay(info: dict) -> None:
            self._last_relay = dict(info)
            self.server.broadcast({"type": "relay", **info})

        # Real-time 2-stage pipelined LLM -> TTS streaming (zero gap + instant barge-in!)
        stream_tts = self.speaker.start_stream(
            lang=lang,
            on_speaking_start=lambda first_txt: self._set_state(
                "speaking", first_txt, "", capture=False, rms=0.0,
            ),
        )
        self._active_stream = stream_tts
        try:
            reply = self.router.answer(
                text,
                lang=lang,
                on_partial=stream_tts.feed,
                on_ack=_on_ack,
                on_relay=_on_relay,
                cancel=cancel_ev,
                decision=decision,
            )
            if cancel_ev.is_set() or self._cancel.is_set():
                stream_tts.abort()
                return
            if not reply.ok:
                stream_tts.abort()
                msg = "I couldn't reach any configured AI provider, including the local model."
                self._set_state("error", "No brain available.", reply.error or "", capture=False)
                self.server.broadcast({"type": "transcript", "role": "assistant",
                                       "text": msg, "source": "none"})
                self._speak(msg, lang, cancel=cancel_ev)
                time.sleep(0.6)
                self._set_state("idle", "", "", capture=False)
                return

            spoken = reply.text.strip()
            self.server.broadcast({"type": "transcript", "role": "assistant",
                                   "text": spoken, "source": reply.source})
            self._set_state("speaking", spoken, "", capture=False,
                            source=reply.source, rms=0.0)
            if not cancel_ev.is_set() and not self._cancel.is_set():
                stream_tts.finish(spoken)
            else:
                stream_tts.abort()
            if not cancel_ev.is_set():
                self._set_state("idle", "", "", capture=False, source="")
        finally:
            if self._active_stream is stream_tts:
                self._active_stream = None

    def _speak(self, text: str, lang: str, cancel: threading.Event | None = None) -> None:
        if not text:
            return
        if self._cancel.is_set() or (cancel is not None and cancel.is_set()):
            return
        ok = self.speaker.say(text, lang)
        if not ok:
            self.log.write("tts", category="voice", result="fail", source="local",
                           error="synthesis or playback failed")

    def _fail(self, message: str) -> None:
        self._set_state("error", "Error", message, capture=False)
        self.log.write("error", category="engine", result="fail", error=message)
        self.server.broadcast({"type": "error", "error": message})
        time.sleep(1.0)
        self._set_state("idle", "", "", capture=False)

    # ==================================================================
    # deterministic execution
    # ==================================================================
    def _execute(self, intent: deterministic.Intent) -> tuple[bool, str]:
        name = intent.name
        slots = intent.slots
        tier = self.confirmer.tier(name)

        if tier == safety.HIGH and self.cfg["safety"].get("confirm_high_risk", True):
            approved = self.confirmer.require(name, slots)
            if not approved:
                self.log.write(name, category="action", result="denied",
                               params=slots, source="deterministic")
                return False, "Cancelled."

        try:
            ok, message = self._run_intent(name, slots, intent.lang)
        except Exception as exc:
            self.log.write(name, category="action", result="fail", params=slots,
                           error=f"{type(exc).__name__}: {exc}", source="deterministic")
            return False, f"That failed: {exc}"

        self.log.write(name, category="action", result="ok" if ok else "fail",
                       params=slots, error=None if ok else message, source="deterministic",
                       verified="verified")
        return ok, message

    def _run_intent(self, name: str, slots: dict, lang: str = "en") -> tuple[bool, str]:
        is_ar = lang == "ar"
        if name == "time":
            if is_ar:
                hour = time.strftime("%I").lstrip("0") or "12"
                minute = time.strftime("%M")
                period = "صباحاً" if time.strftime("%p") == "AM" else "مساءً"
                return True, f"الساعة الآن {hour}:{minute} {period}."
            return True, "It's " + time.strftime("%I:%M %p").lstrip("0").lower() + "."
        if name == "date":
            if is_ar:
                days = {
                    "Monday": "الاثنين", "Tuesday": "الثلاثاء", "Wednesday": "الأربعاء",
                    "Thursday": "الخميس", "Friday": "الجمعة", "Saturday": "السبت", "Sunday": "الأحد",
                }
                months = {
                    "January": "يناير", "February": "فبراير", "March": "مارس", "April": "أبريل",
                    "May": "مايو", "June": "يونيو", "July": "يوليو", "August": "أغسطس",
                    "September": "سبتمبر", "October": "أكتوبر", "November": "نوفمبر", "December": "ديسمبر",
                }
                d = days.get(time.strftime("%A"), time.strftime("%A"))
                m = months.get(time.strftime("%B"), time.strftime("%B"))
                return True, f"اليوم هو {d}، {int(time.strftime('%d'))} {m} {time.strftime('%Y')}."
            return True, "Today is " + time.strftime("%A, %d %B %Y") + "."
        if name == "sysinfo":
            ok, msg, _ = system.sysinfo()
            return ok, msg
        if name == "volume_set":
            ok, msg = system.volume_set(int(slots["level"]))
            if ok and is_ar:
                msg = f"تم ضبط الصوت على {max(0, min(150, int(slots['level'])))} بالمئة."
            return ok, msg
        if name == "volume_step":
            ok, msg = system.volume_step(int(slots["delta"]))
            if ok and is_ar:
                msg = "تم رفع الصوت." if int(slots["delta"]) >= 0 else "تم خفض الصوت."
            return ok, msg
        if name == "volume_mute":
            ok, msg = system.volume_mute(bool(slots["mute"]))
            if ok and is_ar:
                msg = "تم كتم الصوت." if bool(slots["mute"]) else "تم إلغاء كتم الصوت."
            return ok, msg
        if name == "media_toggle":
            return system.media_toggle()
        if name == "media_next":
            return system.media_next()
        if name == "media_prev":
            return system.media_prev()
        if name == "media_status":
            return system.media_status()
        if name == "lock":
            ok, msg = system.lock_screen()
            if ok and is_ar:
                msg = "تم قفل الشاشة."
            return ok, msg
        if name == "shutdown":
            ok, msg = system.power_off()
            if ok and is_ar:
                msg = "جارٍ إيقاف تشغيل الجهاز الآن."
            return ok, msg
        if name == "reboot":
            ok, msg = system.reboot()
            if ok and is_ar:
                msg = "جارٍ إعادة تشغيل الجهاز الآن."
            return ok, msg
        if name == "suspend":
            ok, msg = system.suspend()
            if ok and is_ar:
                msg = "جارٍ وضع الجهاز في السكون."
            return ok, msg
        if name == "open_apps":
            return apps.launch_many(list(slots.get("apps") or []))
        if name == "open_app":
            app = str(slots.get("app") or "").strip().lower()
            browserish = app in {
                "browser", "web", "internet", "web browser", "default browser",
                "المتصفح", "متصفح",
            }
            if browserish:
                ok, msg, _entry = apps.launch_default_browser()
                if ok:
                    return True, msg
            ok, msg, entry = apps.launch(app)
            if not ok and browserish:
                ok, msg, _entry = apps.launch_default_browser()
            if not ok:
                return False, msg
            return ok, msg
        if name == "open_url":
            url = str(slots["url"])
            if browser.is_connected(timeout=0.6):
                return browser.open_url(url, new_tab=True)
            return files.open_url(url)
        if name == "browser_tabs":
            ok, msg, _tabs = browser.list_tabs()
            return ok, msg
        if name == "browser_read":
            return browser.read_page()
        if name == "browser_click":
            return browser.click_text(str(slots.get("target") or ""))
        if name == "browser_type":
            return browser.type_text(str(slots.get("text") or ""), submit=bool(slots.get("submit", False)))
        if name == "browser_task":
            goal = str(slots.get("goal") or "").strip()
            self._set_state("thinking", "Controlling Vivaldi…", goal[:80], capture=False, rms=0.0)
            ok, msg, _trace = browser.run_task(goal, router=self.router, cancel=self._cancel)
            return ok, msg
        if name == "heartbeat_run":
            self._set_state("thinking", "Running heartbeat…", "", capture=False, rms=0.0)
            return self.heartbeat.run_once(reason="user")
        if name == "heartbeat_add":
            task_txt = str(slots.get("task") or "").strip()
            ok = self.heartbeat.store.add_task(task_txt)
            if ok:
                return True, (f"تمت إضافة مهمة النبض: {task_txt}." if is_ar else f"Added to hourly heartbeat: {task_txt}.")
            return False, "Could not save heartbeat task."
        if name == "desktop_task":
            goal = str(slots.get("goal") or "").strip()
            self._set_state("thinking", "Controlling the desktop…", goal[:80], capture=False, rms=0.0)
            ok, msg, _trace = desktop_agent.run_task(
                goal, router=self.router, confirmer=self.confirmer, cancel=self._cancel,
            )
            return ok, msg
        if name == "desktop_task_stop":
            desktop_agent.request_stop()
            return True, ("وقفت التحكم بالجهاز." if is_ar else "Stopped desktop control.")
        if name == "visual_click":
            target = str(slots.get("target") or "").strip()
            self._set_state("thinking", f"Finding {target[:28]}…", "", capture=False, rms=0.0)
            ok, msg = desktop.find_and_click_visual(target, clicks=1)
            if ok and is_ar:
                return True, f"تم تحديد موقع {target} والنقر عليه مباشرة."
            return ok, msg
        if name == "screen_see":
            self._set_state("thinking", "Looking at screen…", "", capture=False, rms=0.0)
            q = str(slots.get("question") or "").strip()
            ok, msg, _path = desktop.see_screen(q, grid=False)
            return ok, msg
        if name == "screenshot":
            ok, msg, path = desktop.capture_screen(grid=False, allow_prompt=True)
            if not ok:
                ok, msg, path = screen.capture(keep=False)
                if ok and path:
                    screen.cleanup(path)
            return ok, msg
        if name == "call_phone":
            delay_s = int(slots.get("delay_seconds") or 0)
            is_alarm = bool(slots.get("is_alarm", False))
            at_label = str(slots.get("at_label") or "")
            reason = str(slots.get("reason") or ("جارفس يتصل بك الآن" if is_ar else "Jarvis calling you now"))
            if delay_s > 0:
                res = phone_caller.schedule_call_user(
                    reason, delay_seconds=delay_s, ring_phone=True, include_voice=False,
                    is_alarm=is_alarm, at_label=at_label,
                )
                label = phone_caller.format_delay(delay_s, is_ar=is_ar)
                if is_ar:
                    if is_alarm and at_label:
                        return True, f"تم ضبط مكالمة الاستيقاظ على الساعة {at_label} (بعد {label}) — سيرن تطبيق جارفيس تلقائياً."
                    return True, f"حاضر، سأرن على تطبيق جارفيس على هاتفك بعد {label}."
                if is_alarm and at_label:
                    return True, f"Wake-up call armed for {at_label} (in {label}) — the Jarvis app will ring automatically."
                return True, f"Got it — I will ring the Jarvis app on your phone in {label}."
            self._set_state("thinking", "Ringing your Jarvis app…", "", capture=False, rms=0.0)
            res = phone_caller.call_user(reason, ring_phone=True, include_voice=False, is_alarm=is_alarm, at_label=at_label)
            if res.get("ok"):
                if is_ar:
                    return True, "برن الآن على تطبيق جارفيس مباشرة على هاتفك."
                return True, "Ringing the Jarvis app on your phone right now."
            return False, ("تعذر الوصول إلى خادم الاتصال حالياً." if is_ar else "Could not reach the phone call server.")
        if name == "clipboard_read":
            return self._clipboard_read()
        if name == "clipboard_write":
            return self._clipboard_write(str(slots["text"]))
        if name == "timer":
            secs = float(slots["seconds"])
            label = str(slots.get("label") or ("مؤقت" if is_ar else "timer"))
            self.timers.add(secs, label)
            if is_ar:
                return True, f"تم ضبط مؤقت لمدة {system.human_duration(secs)}."
            return True, f"Timer set for {system.human_duration(secs)}."
        if name == "file_search":
            ok, msg, _hits = files.search(str(slots.get("query", "")))
            return ok, msg
        if name == "generate_image":
            desc = str(slots.get("prompt") or "").strip()
            prefer_local = bool(slots.get("local")) or (
                str(self.cfg.get("brain", {}).get("image_provider", "auto")) == "local"
            )
            local_model = str(
                self.cfg.get("brain", {}).get("local_image_model", images.DEFAULT_LOCAL_MODEL)
            )
            self._set_state("thinking", "Generating image…", desc[:80], capture=False, rms=0.0)
            ok, msg, saved_path, final_prompt = images.generate(
                desc,
                router=self.router,
                prefer_local=prefer_local,
                local_model=local_model,
                cancel=self._cancel,
                open_viewer=True,
            )
            if ok and saved_path is not None:
                self.server.broadcast({
                    "type": "image",
                    "path": str(saved_path),
                    "prompt": final_prompt,
                })
                if is_ar:
                    msg = f"تم إنشاء الصورة وحفظها في مجلد الصور باسم {saved_path.name}."
            return ok, msg
        if name == "wifi":
            return self._nmcli("wifi", bool(slots["on"]))
        if name == "bluetooth":
            return self._nmcli("bluetooth", bool(slots["on"]))
        return False, "I don't know how to do that yet."

    def _clipboard_read(self) -> tuple[bool, str]:
        for tool in ("wl-paste", "xclip"):
            exe = __import__("shutil").which(tool)
            if not exe:
                continue
            argv = [exe] if tool == "wl-paste" else [exe, "-selection", "clipboard", "-o"]
            try:
                p = subprocess.run(argv, capture_output=True, text=True, timeout=3)
                if p.returncode == 0:
                    content = p.stdout.strip()
                    if not content:
                        return True, "Your clipboard is empty."
                    return True, "Your clipboard says: " + content[:200]
            except (OSError, subprocess.TimeoutExpired):
                continue
        return False, "I can't read the clipboard on this session."

    def _clipboard_write(self, text: str) -> tuple[bool, str]:
        import shutil as _sh

        exe = _sh.which("wl-copy") or _sh.which("xclip")
        if not exe:
            return False, "No clipboard tool available."
        argv = [exe] if exe.endswith("wl-copy") else [exe, "-selection", "clipboard"]
        try:
            p = subprocess.run(argv, input=text, text=True, timeout=3)
            return (True, "Copied.") if p.returncode == 0 else (False, "Copy failed.")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Copy failed: {exc}"

    def _nmcli(self, what: str, on: bool) -> tuple[bool, str]:
        import shutil as _sh

        if not _sh.which("nmcli"):
            return False, "NetworkManager is not available."
        if what == "wifi":
            rc = subprocess.run(["nmcli", "radio", "wifi", "on" if on else "off"],
                                capture_output=True, text=True)
        else:
            if not _sh.which("bluetoothctl"):
                return False, "Bluetooth is not available."
            rc = subprocess.run(["bluetoothctl", "power", "on" if on else "off"],
                                capture_output=True, text=True)
        if rc.returncode == 0:
            return True, f"{what.capitalize()} {'on' if on else 'off'}."
        return False, f"Could not change {what}: {rc.stderr.strip()[:120]}"

    # ==================================================================
    # confirmations & timers
    # ==================================================================
    def _on_confirm_request(self, pending: safety.Pending) -> None:
        self._set_state("confirming", pending.description, "", capture=False)
        self.server.broadcast({
            "type": "confirm", "action": pending.action,
            "description": pending.description, "timeout": self.confirmer.timeout,
        })
        threading.Thread(
            target=lambda: self._speak(f"Shall I {pending.description}?", "en"),
            daemon=True,
        ).start()

    def _on_timer(self, label: str) -> None:
        system.notify("Jarvis RK 800", f"Reminder: {label}", "alarm-symbolic")
        self.server.broadcast({"type": "timer_fired", "label": label})
        lang = self.cfg["voice"].get("default_language", "en")
        self._set_state("speaking", f"Reminder: {label}", "", capture=False, source="timer")
        self._speak(f"Reminder: {label}." if lang == "en" else f"تذكير: {label}.", lang)
        self._set_state("idle", "", "", capture=False)

    def _on_heartbeat_result(self, text: str, source: str) -> None:
        self.server.broadcast({
            "type": "transcript", "role": "assistant",
            "text": f"[Heartbeat] {text}", "source": source,
        })
        if self.cfg.get("heartbeat", {}).get("speak_enabled", False):
            lang = deterministic._lang(text)
            self._set_state("speaking", text, "", capture=False, source="heartbeat")
            self._speak(text, lang)
            self._set_state("idle", "", "", capture=False)

    # ==================================================================
    # lifecycle
    # ==================================================================
    def start(self) -> None:
        paths.ensure_dirs()
        self.server.start()
        threading.Thread(target=self._work_loop, name="work", daemon=True).start()
        threading.Thread(target=self._state_loop, name="state", daemon=True).start()
        self.heartbeat.start()

        if self.cfg["wake"].get("enabled", True):
            self.wake = WakeDetector(
                self.cfg, on_wake=self._on_wake,
                on_error=lambda m: self.server.broadcast({"type": "wake_error", "error": m}),
            )
            self.wake.start()
        if self.cfg["voice"].get("ack_enabled", True):
            threading.Thread(target=self.speaker.prewarm, daemon=True).start()
        # Pre-warm Whisper STT + desktop apps cache so the very first voice command is instant
        threading.Thread(
            target=lambda: stt.warm(
                model_name=self.cfg["voice"].get("stt_model", "small"),
                threads=int(self.cfg["voice"].get("stt_threads", 6)),
                compute=self.cfg["voice"].get("stt_compute", "int8"),
            ),
            name="stt-prewarm",
            daemon=True,
        ).start()
        threading.Thread(target=apps.entries, name="apps-prewarm", daemon=True).start()
        if self.cfg.get("decision", {}).get("prewarm", True):
            self.router.decision.start_prewarm()

        self.log.write("engine_start", category="engine", result="ok",
                       params={"wake": bool(self.wake)})
        self._set_state("idle", "", "", capture=False)

    def _on_wake(self, phrase: str) -> None:
        if self._wake_paused or self._stop.is_set():
            return
        now = time.monotonic()
        # Prevent double-triggers, queued wake spam, or echo right after listening/speaking
        if now - getattr(self, "_last_wake_ts", 0.0) < 2.5:
            return
        if now - getattr(self, "_last_listen_end", 0.0) < 1.5:
            return
        if not self._jobs.empty():
            return
        with self._state_lock:
            if self.state.state in ("listening", "speaking", "thinking"):
                return
        self._last_wake_ts = now
        if self.wake:
            self.wake.pause()
        self.server.broadcast({"type": "wake", "phrase": phrase})
        self._spawn(self._listen_and_respond, True)

    def shutdown(self) -> None:
        self._stop.set()
        self._cancel.set()
        try:
            self.heartbeat.stop()
        except Exception:
            pass
        try:
            self.speaker.stop()
            self.speaker.cleanup()
        except Exception:
            pass
        if self.wake:
            self.wake.stop()
        try:
            self.conversation.close()
        except Exception:
            pass
        self.server.stop()
        self.log.write("engine_stop", category="engine", result="ok")
        time.sleep(0.2)


def acquire_lock() -> Any:
    lock_path = paths.runtime_dir() / "engine.lock"
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return fh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jarvis-engine")
    ap.add_argument("--foreground", action="store_true")
    args = ap.parse_args(argv)

    paths.ensure_dirs()
    lock = acquire_lock()
    if lock is None:
        print("another engine instance is already running", file=sys.stderr)
        return 2

    cfg, warnings = rkconfig.load()
    for w in warnings:
        print(f"[config] {w}", file=sys.stderr)

    engine = Engine(cfg)
    engine.start()

    def on_signal(_signum, _frame):
        # Async-signal-safe: never run locks/I/O inside signal handler
        engine._cancel.set()
        engine._stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    print(f"jarvis-rk-800 engine ready (socket {paths.socket_path()})", flush=True)
    try:
        while not engine._stop.is_set():
            engine._stop.wait(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            engine.shutdown()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
