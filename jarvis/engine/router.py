"""Three-tier routing with local memory and conversation context.

Priority is fixed and intentional:

1. OpenCode Free AI (MiMo)
2. OpenCode Free LLM Auto Router (`free-llm/auto:fast`)
3. Local Qwen-VL (Ollama)

Deterministic intents are handled before the router by the daemon. This module
never hides which path answered, never silently uses a paid model, and keeps a
short cooldown after repeated failures so a dead endpoint cannot burn time on
every request.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Callable

from .. import logging as rklog
from . import omni_local
from .brains import opencode as oc_brain
from .brains.free_llm import AutoRouterBrain
from .brains.local import LocalBrain
from .brains.mimo import MimoBrain, Reply
from .conversation import ConversationStore
from .laya_decision import DecisionResult, LayaDecisionEngine
from .mediator import VoiceMediator, clean_for_speech, strip_thinking

LOCAL_SYSTEM = (
    "You are JARVIS RK 800, {user_name}'s intelligent, warm, natural AI companion speaking aloud. "
    "Talk like a real sharp human partner — warm, calm, confident, direct, zero robotic phrasing. "
    "In Arabic use smooth natural conversational Arabic (warm Levantine/Modern Arabic, never stiff customer-service Arabic like 'يسعدني مساعدتك' or 'يا سيدي'). "
    "In English speak crisp, natural, lightly witty conversational English (never call the user 'sir'). "
    "Reply in 1 to 3 concise spoken sentences (under 50 words). "
    "ZERO markdown, ZERO lists, ZERO asterisks, ZERO code, ZERO emoji. "
    "Answer directly first in the same language as the user ({lang_name}); never restate the question or invent facts. "
    "Use your tools whenever asked to control apps, browser, system status, phone calls, or alarms; never claim an action succeeded unless confirmed."
)

LANG_NAMES = {"en": "English", "ar": "Arabic", "ru": "Russian", "it": "Italian"}
PROVIDER_ORDER = ("mimo", "free_llm", "local")


class Router:
    def __init__(
        self,
        cfg: dict,
        log: rklog.ActionLog | None = None,
        *,
        memory=None,
        conversation: ConversationStore | None = None,
        tool_executor=None,
    ):
        self.cfg = cfg
        self.log = log
        self.memory = memory
        self.conversation = conversation
        self.tool_executor = tool_executor
        self.mimo = MimoBrain(cfg, log)
        self.auto_router = AutoRouterBrain(cfg, log)
        self.local = LocalBrain(cfg, log)
        self.decision = LayaDecisionEngine(cfg, log)
        self.mediator = VoiceMediator(cfg)
        turns = max(0, min(50, int(self._brain_cfg().get("history_turns", 8))))
        self._history: deque[tuple[str, str]] = deque(maxlen=max(2, turns * 2))

    def user_name(self) -> str:
        raw = str((self.cfg.get("app") or {}).get("user_name") or "User").strip()
        return raw or "User"

    def decide(self, text: str) -> DecisionResult:
        return self.decision.decide(text)

    def reset_cooldowns(self) -> None:
        self.mimo.reset_cooldowns()
        self.auto_router.reset_cooldowns()

    def active_session_info(self) -> dict:
        follow = bool(self._brain_cfg().get("opencode_follow_active", False))
        if follow:
            act = oc_brain.get_active_opencode_session()
            if act:
                return {
                    "id": str(act.get("id") or ""),
                    "title": str(act.get("title") or "Active OpenCode Session"),
                    "follow_active": True,
                    "dedicated": False,
                }
        cfg_pinned = str(self._brain_cfg().get("opencode_session_id") or "").strip()
        if cfg_pinned:
            title = "Pinned Session"
            for item in oc_brain.list_live_sessions(limit=25):
                if item.get("id") == cfg_pinned:
                    title = str(item.get("title") or title)
                    break
            return {
                "id": cfg_pinned,
                "title": title,
                "follow_active": False,
                "dedicated": False,
            }
        # Dedicated single "JARVIS RK 800" OpenCode session
        shared = oc_brain.load_shared_session_id() or ""
        if not shared:
            shared = oc_brain._find_existing_jarvis_session() or ""
        return {
            "id": shared,
            "title": f"{oc_brain.SESSION_TITLE} (Dedicated)",
            "follow_active": False,
            "dedicated": True,
        }

    # ------------------------------------------------------------------
    def _brain_cfg(self) -> dict:
        return self.cfg.get("brain", {}) if isinstance(self.cfg, dict) else {}

    def _privacy_cfg(self) -> dict:
        return self.cfg.get("privacy", {}) if isinstance(self.cfg, dict) else {}

    def status(self) -> dict:
        brain = self._brain_cfg()
        return {
            "primary": brain.get("primary", "mimo"),
            "order": list(PROVIDER_ORDER),
            "mimo": self.mimo.status(),
            "free_llm": self.auto_router.status(),
            "local": {
                "model": self.local.model,
                "url": self.local.url,
                "enabled": bool(brain.get("fallback_enabled", True)),
            },
            "decision": self.decision.status(),
            "memory": {
                "injected": bool(brain.get("memory_context_enabled", True)),
                "conversation_saved": bool(self._privacy_cfg().get("save_conversations", True)),
                "turns": self.conversation.count() if self.conversation else len(self._history),
            },
        }

    def health(self) -> dict:
        local_ok, local_msg = self.local.health()
        return {
            "mimo": {
                "configured": self.mimo.enabled(),
                "model": self.mimo.model,
                "tripped": self.mimo.tripped(),
            },
            "free_llm": {
                "configured": self.auto_router.enabled(),
                "model": self.auto_router.model,
                "tripped": self.auto_router.tripped(),
            },
            "local": {"ok": local_ok, "message": local_msg, "model": self.local.model},
        }

    # ------------------------------------------------------------------
    def add_turn(self, user: str, assistant: str, *, source: str = "",
                 lang: str = "") -> None:
        user = user.strip()[:400]
        assistant = assistant.strip()[:400]
        if not user or not assistant:
            return
        self._history.append(("user", user))
        self._history.append(("assistant", assistant))
        if self.conversation is not None:
            self.conversation.add_turn(user, assistant, source=source, lang=lang)

    def reset_history(self) -> None:
        self._history.clear()
        if self.conversation is not None:
            self.conversation.clear()

    def _recent_turns(self) -> list[tuple[str, str]]:
        # Hard cap on injected tail length (tokens/turns) to keep prompts tight
        # and prevent repetitive context spirals.
        hard_cap = 12
        limit = max(2, min(int(self._brain_cfg().get("history_turns", 8)) * 2, hard_cap))
        rows: list[tuple[str, str]] = []
        if self.conversation is not None:
            rows = [
                (role, text)
                for role, text in self.conversation.recent(limit)
                if role in {"user", "assistant"} and text.strip()
            ]
        if rows:
            return rows[-limit:]
        return list(self._history)[-limit:]

    def _provider_order(self, force: str | None = None) -> list[str]:
        if force == "omni":
            return ["omni"]
        if force in PROVIDER_ORDER:
            return [force]
        brain = self._brain_cfg()
        primary = str(brain.get("primary") or "mimo")
        order = list(PROVIDER_ORDER)
        if primary == "omni":
            order.insert(0, "omni")
        elif primary in order and primary != order[0]:
            order.remove(primary)
            order.insert(0, primary)
        if not brain.get("fallback_enabled", True):
            order = order[:1]
        return order

    def online_ready(self) -> bool:
        return (
            (self.mimo.enabled() and not self.mimo.tripped())
            or (self.auto_router.enabled() and not self.auto_router.tripped())
        )

    def _prompt(self, text: str) -> str:
        parts: list[str] = []
        brain = self._brain_cfg()

        if brain.get("memory_context_enabled", True) and self.memory is not None:
            try:
                soul = str(self.memory.soul_summary(900) or "").strip()
            except Exception:
                soul = ""
            if soul:
                parts.append("Soul (character bible):\n" + soul)
            try:
                summary = str(self.memory.summary(1400) or "").strip()
            except Exception:
                summary = ""
            if summary:
                parts.append(
                    "Master memory (identity and standing rules):\n" + summary
                )

        turns = self._recent_turns()
        if turns:
            ctx = "\n".join(f"{role}: {value}" for role, value in turns)
            parts.append("Recent conversation (oldest first):\n" + ctx)

        active_desk = str((self.cfg.get("app") or {}).get("desktop_engine") or "tine").strip().lower()
        desk_note = (
            "`tine` CLI (zero-popup GNOME Wayland + glowing visual AI cursor + AT-SPI2/uinput, primary) and `deskdive` MCP (backup)"
            if active_desk == "tine"
            else "`deskdive` MCP (GUI-less ~30ms GNOME Wayland capture + `/dev/uinput`, primary) and `tine` CLI (backup)"
        )
        parts.append(
            "Capabilities: You are inside your single connected OpenCode session with full access to all "
            "installed OpenCode MCPs (including `browse` / OpenCode Browse for the user's real live Vivaldi browser, "
            "`jarvis-desktop` for live screen/mouse/keyboard/apps + `desktop_point` virtual cursor + `desktop_call_phone` "
            f"to ring/call the user's phone for free, desktop control via {desk_note}, "
            "`obsidian-brain` for Obsidian notes, `voicebox` for local GPU TTS, "
            "`playwright`, `filesystem`, `memory`, `context7`, `rea`) and all installed OpenCode skills.\n"
            "CRITICAL BROWSER VISIBILITY RULE: Whenever the user asks to search the web, look something up, open a "
            "website, check YouTube/news/prices, or browse anything — ALWAYS open and work visibly right in front of "
            "the user in their real Vivaldi browser using the `browse` MCP (`navigate` with `keepVisible: true`, "
            "`snapshot`, `click`, `fill`, `type`, `scroll`, `browse_point`) on the active foreground tab! NEVER silently "
            "scrape or search in the background with curl/ddg/headless unless the user explicitly asks to search quietly "
            "in the background. The `browse` MCP automatically brings Vivaldi & the tab to the foreground and glides "
            "your glowing Virtual AI Cursor (`browse_point`) onto every element you inspect, click, or type into so the "
            "user can watch you work live. For desktop highlighting without hijacking the user's mouse, use `desktop_point`.\n"
            "Voice reply style: speak naturally, warmly, and directly like a movie-level J.A.R.V.I.S. human partner — "
            "smooth conversational Arabic (Jordanian/Levantine-friendly Modern Arabic) or crisp natural English, "
            "1 to 3 concise spoken sentences, answer first, zero filler ('بالتأكيد!'/'يسعدني مساعدتك'/'sir'/'يا سيدي'), "
            "zero markdown, zero bullet lists, zero emojis.\n"
            "Current message: " + str(text).strip()
        )
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    def answer(
        self,
        text: str,
        lang: str = "en",
        *,
        on_partial: Callable[[str], None] | None = None,
        on_ack: Callable[[str], None] | None = None,
        on_relay: Callable[[dict], None] | None = None,
        cancel: threading.Event | None = None,
        force: str | None = None,
        save_history: bool = True,
        decision: DecisionResult | None = None,
    ) -> Reply:
        brain_cfg = self._brain_cfg()
        # System-1 Laya Decision Engine: calibrated route, risk gate, and brain tier
        if decision is None and save_history:
            decision = self.decision.decide(text)
            if self.log:
                self.log.write(
                    "laya_decision",
                    category="decision",
                    result="ok",
                    params=decision.as_dict(),
                    source=decision.engine,
                )
        dec_dict = decision.as_dict() if decision is not None else {}

        # Memory + recent conversation context are always baked into the prompt
        # so every path (mediator delegate, normal routing, local fallback) sees them.
        prompt = self._prompt(text) if save_history else str(text).strip()
        if decision is not None and save_history:
            prompt = (
                f"[System-1 Laya Decision: route={decision.route} ({decision.route_confidence:.2f}), "
                f"tier={decision.brain_tier}, risk={decision.risk_prob:.2f}]\n\n" + prompt
            )
        attempted: set[str] = set()

        use_mediator = (
            save_history
            and force is None
            and bool(brain_cfg.get("mediator_enabled", True))
            and self.online_ready()
        )

        # Antigravity-style Voice Mediator: instant zero-thinking triage + clean
        # expanded prompt written straight into the user's currently open OpenCode session.
        if use_mediator:
            sess = self.active_session_info()
            sid = str(sess.get("id") or "")
            stitle = str(sess.get("title") or "")
            tail = oc_brain.read_session_tail(sid, limit=4) if sid else ""
            plan = self.mediator.mediate(
                text,
                lang=lang,
                session_title=stitle,
                session_tail=tail,
                laya_route=decision.route if decision is not None else "",
            )
            if cancel is not None and cancel.is_set():
                return Reply(ok=False, source="mediator", error="cancelled")

            # No fast mediator backend (free-llm / Ollama) answered ->
            # don't intercept; fall through to normal three-tier routing
            # so the local Ollama fallback can still answer (with memory + history).
            if plan.backend != "fallback":
                if plan.mode == "chat" and plan.reply:
                    if on_relay:
                        on_relay({
                            "mode": "chat",
                            "heard": text.strip(),
                            "prompt": "",
                            "ack": "",
                            "spoken": plan.reply,
                            "session_id": sid,
                            "session_title": stitle,
                            "status": "done",
                            "latency_ms": round(plan.latency_ms, 1),
                            "decision": dec_dict,
                        })
                    self.add_turn(text, plan.reply, source=plan.backend, lang=lang)
                    return Reply(
                        text=plan.reply,
                        ok=True,
                        source=plan.backend,
                        latency_total=plan.latency_ms / 1000.0,
                        latency_first=plan.latency_ms / 1000.0,
                        extra={"decision": dec_dict} if dec_dict else {},
                    )

                # Delegate directly to the user's active OpenCode session!
                if on_relay:
                    on_relay({
                        "mode": "delegate",
                        "heard": text.strip(),
                        "prompt": plan.opencode_prompt,
                        "ack": plan.ack,
                        "spoken": "",
                        "session_id": sid,
                        "session_title": stitle,
                        "status": "running",
                        "latency_ms": round(plan.latency_ms, 1),
                        "decision": dec_dict,
                    })
                if on_ack and plan.ack:
                    try:
                        on_ack(plan.ack)
                    except Exception:
                        pass

                # Send ONLY the clean, precise expanded instruction into OpenCode (no bloat!)
                clean_prompt = plan.opencode_prompt
                if save_history:
                    # Inject master memory + recent conversation context before the task.
                    clean_prompt = prompt + "\n\n---\nOpenCode task: " + clean_prompt
                order = [s for s in self._provider_order() if s != "local"]
                errors: list[str] = []
                for source in order:
                    if source in attempted:
                        continue
                    attempted.add(source)
                    provider = self.mimo if source == "mimo" else self.auto_router
                    if not provider.enabled() or provider.tripped():
                        continue
                    reply = provider.ask(clean_prompt, cancel=cancel, on_partial=None)
                    if reply.ok and reply.text.strip():
                        spoken = self.mediator.summarize_for_voice(text, reply.text, lang=lang)
                        reply.text = spoken
                        if dec_dict:
                            reply.extra = {**(reply.extra or {}), "decision": dec_dict}
                        if on_relay:
                            on_relay({
                                "mode": "delegate",
                                "heard": text.strip(),
                                "prompt": plan.opencode_prompt,
                                "ack": plan.ack,
                                "spoken": spoken,
                                "session_id": str((reply.extra or {}).get("session_id") or sid),
                                "session_title": stitle,
                                "status": "done",
                                "latency_ms": round(reply.latency_total * 1000.0, 1),
                                "decision": dec_dict,
                            })
                        self.add_turn(text, spoken, source=source, lang=lang)
                        return reply
                    errors.append(f"{source}: {reply.error}")

                # OpenCode paths (mimo / free-llm) both failed under mediator mode ->
                # fall through to normal three-tier routing so the local Ollama
                # fallback can still answer (with memory + history).

        order = [s for s in self._provider_order(force=force) if s not in attempted]
        # Let Laya promote fast local replies for simple greetings / small talk when safe.
        if (
            force is None
            and decision is not None
            and decision.route == "chat"
            and decision.brain_tier == "fast_local"
            and decision.route_confidence >= self.decision.confidence_threshold
            and bool(brain_cfg.get("fallback_enabled", True))
            and "local" in order
            and order[0] != "local"
            and not use_mediator
        ):
            order.remove("local")
            order.insert(0, "local")

        errors = []
        for source in order:
            if source == "omni":
                try:
                    omni_url = str((self.cfg.get("omni") or {}).get("url") or omni_local.DEFAULT_URL)
                    sys_msg = LOCAL_SYSTEM.format(
                        user_name=self.user_name(),
                        lang_name=LANG_NAMES.get(lang, "English"),
                    )
                    text_out, dt_ms = omni_local.chat(
                        [
                            {"role": "system", "content": sys_msg},
                            {"role": "user", "content": prompt},
                        ],
                        url=omni_url,
                        auto_start=True,
                    )
                    reply = Reply(
                        text=text_out,
                        ok=bool(text_out),
                        source="omni",
                        model="Qwen2.5-Omni-3B",
                        latency_total=dt_ms / 1000.0,
                        error="" if text_out else "empty response from omni",
                    )
                except Exception as exc:
                    reply = Reply(text="", ok=False, source="omni", error=str(exc))
            elif source == "local":
                local_kwargs: dict = {
                    "system": LOCAL_SYSTEM.format(
                        user_name=self.user_name(),
                        lang_name=LANG_NAMES.get(lang, "English"),
                    ),
                    "cancel": cancel,
                    "on_partial": on_partial,
                }
                if save_history and self.tool_executor is not None:
                    from .tools import TOOL_SCHEMAS

                    local_kwargs["tools"] = TOOL_SCHEMAS
                    local_kwargs["tool_executor"] = self.tool_executor.execute
                reply = self.local.ask(prompt, **local_kwargs)
            else:
                provider = self.mimo if source == "mimo" else self.auto_router
                if not provider.enabled():
                    errors.append(f"{source}: disabled")
                    continue
                if provider.tripped():
                    errors.append(f"{source}: cooling down")
                    continue
                reply = provider.ask(prompt, cancel=cancel, on_partial=on_partial)

            if reply.ok and reply.text.strip():
                reply.text = clean_for_speech(strip_thinking(reply.text)) if save_history else strip_thinking(reply.text)
                if dec_dict:
                    reply.extra = {**(reply.extra or {}), "decision": dec_dict}
                if save_history:
                    self.add_turn(text, reply.text, source=source, lang=lang)
                return reply
            errors.append(f"{source}: {reply.error}")

        if self.log:
            self.log.write("brain_all_failed", category="brain", result="fail",
                           error="; ".join(errors))
        return Reply(
            text="", ok=False, source="none",
            error="; ".join(errors) or "no brain available",
        )
