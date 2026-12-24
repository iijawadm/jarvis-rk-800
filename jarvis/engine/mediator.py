"""Antigravity-style Zero-Thinking Voice Mediator between User Voice and OpenCode.

Mirrors Antigravity's Talker <-> Brain architecture exclusively inside Jarvis:
1. Listens to casual spoken Arabic/English from the user.
2. Uses local Free-LLM Router (`auto:fast`, zero thinking) or local Ollama (`think: false`)
   to decide in ~0.5-1.2s whether this is:
   - `chat`: quick conversational reply (answered immediately by voice, zero OpenCode clutter)
   - `delegate`: any real action/task/coding/browser/DeskDive/file request -> returns:
       * `ack`: crisp 1-sentence spoken acknowledgement spoken IMMEDIATELY while OpenCode works
       * `prompt`: clean, detailed, unambiguous instruction written straight into the user's
         currently open OpenCode session (e.g. "روح افتح يوتيوب فيديو LTT" ->
         "Open YouTube in Vivaldi and search for and play the latest Linus Tech Tips (LTT) video.")
3. Summarizes OpenCode's technical reply into 1-2 natural spoken sentences (no markdown/code/URLs).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
_MD_RE = re.compile(r"[*_#~>|]+")
_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")


def strip_thinking(text: str) -> str:
    """Remove any <think>...</think> reasoning blocks completely."""
    if not text:
        return ""
    cleaned = _THINK_RE.sub("", text)
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[-1]
    return cleaned.strip()


def clean_for_speech(text: str, max_chars: int = 340) -> str:
    """Strip markdown, code blocks, and URLs so TTS sounds natural and crisp."""
    s = strip_thinking(text)
    s = _CODE_BLOCK_RE.sub(" ", s)
    s = _LINK_RE.sub(r"\1", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _MD_RE.sub(" ", s)
    s = re.sub(r"(?m)^\s*(?:[-•*]+|\d+[.)])\s+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        cut = s[:max_chars]
        for sep in (". ", "؟ ", "! ", "، ", " "):
            idx = cut.rfind(sep)
            if idx > max_chars // 2:
                cut = cut[: idx + (0 if sep == " " else 1)]
                break
        s = cut.strip()
    return s


def _free_llm_key() -> str:
    cfg_path = Path.home() / ".free-llm/config.json"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return str(data.get("api_key") or "").strip()
    except Exception:
        return ""


@dataclass
class MediationPlan:
    mode: str  # "chat" | "delegate"
    ack: str
    opencode_prompt: str
    reply: str = ""
    latency_ms: float = 0.0
    backend: str = "fast"


_MEDIATE_SYSTEM = """You are JARVIS, {user_name}'s ultra-fast voice relay sitting between their voice and their active OpenCode session.
NO THINKING. Output ONLY valid JSON on a single line, nothing else.

STRICT RULE:
EVERY user message MUST be sent to OpenCode ("mode": "delegate"). NEVER answer from your own head.
- "ack": ONE ultra-short natural spoken confirmation in the user's language (under 10 words, no filler like 'بالتأكيد' or 'يا سيدي') saying you are forwarding to the current OpenCode session.
- "prompt": A crystal-clear, faithful, self-contained, actionable prompt to write straight into {user_name}'s currently open OpenCode session (continuing its current context when they say "do this", "fix it", "سوّي لي ذي", etc.). Match their exact intent — do NOT invent unrelated tasks. For ANY app-open (e.g. Vivaldi, YouTube, Files), browser, or desktop UI request, instruct OpenCode to use the active visual desktop engine ({desktop_engine_hint}) visually on screen (mouse clicks + typing, search before clicking videos, NO Browse MCP and NO URL shortcuts).
- "reply": ""

JSON schema:
{{"mode":"delegate","ack":"...","prompt":"...","reply":""}}"""

_SUMMARIZE_SYSTEM = """You are JARVIS speaking aloud to {user_name}. NO THINKING.
Summarize the OpenCode task result into 1 to 2 crisp, natural spoken sentences in the user's language ({lang_name}).
Rules: zero markdown, zero bullet lists, zero file paths, zero URLs, zero code, zero filler ('بالتأكيد'/'يا سيدي'/'sir'). Report only the real outcome clearly."""


class VoiceMediator:
    """Zero-thinking fast mediator: voice <-> active OpenCode session."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    def _call_fast_llm(
        self,
        system: str,
        user_msg: str,
        *,
        max_tokens: int = 200,
        timeout: float = 7.0,
    ) -> tuple[str, str]:
        """Try Free-LLM Router (auto:fast, zero thinking) -> local Ollama (think: false)."""
        key = _free_llm_key()
        if key:
            payload: dict[str, Any] = {
                "model": "auto:fast",
                "temperature": 0.15,
                "max_tokens": max_tokens,
                "reasoning_effort": "none",
                "thinking": {"type": "disabled"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_msg},
                ],
            }
            req = urllib.request.Request(
                "http://127.0.0.1:4000/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8", "replace"))
                txt = str(body["choices"][0]["message"].get("content") or "")
                cleaned = strip_thinking(txt)
                if cleaned:
                    return cleaned, "free-llm/auto:fast"
            except Exception:
                pass

        # Fast offline fallback: local Ollama with think=false (zero thinking!)
        url = str(self.cfg.get("local", {}).get("url") or "http://127.0.0.1:11434").rstrip("/")
        model = str(self.cfg.get("local", {}).get("mediator_model") or "qwen3:4b")
        ol_payload = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.15, "num_predict": max_tokens, "num_ctx": 2048},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_msg},
            ],
        }
        req = urllib.request.Request(
            f"{url}/api/chat",
            data=json.dumps(ol_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            txt = str((body.get("message") or {}).get("content") or "")
            cleaned = strip_thinking(txt)
            if cleaned:
                return cleaned, f"ollama/{model}"
        except Exception:
            pass
        return "", "fallback"

    def mediate(
        self,
        spoken_text: str,
        *,
        lang: str = "en",
        session_title: str = "",
        session_tail: str = "",
    ) -> MediationPlan:
        t0 = time.perf_counter()
        lang_hint = "Arabic" if lang == "ar" else "English"
        ctx_bits = [f"User language: {lang_hint}"]
        if session_title:
            ctx_bits.append(f"Active OpenCode session title: {session_title}")
        if session_tail:
            ctx_bits.append(f"Recent OpenCode context:\n{session_tail[:600]}")
        ctx_bits.append(f"User spoken request: {spoken_text.strip()}")
        desk_engine = str((self.cfg.get("app") or {}).get("desktop_engine") or "tine").strip().lower()
        desk_hint = "Tine CLI (`tine`, zero-popup GNOME Wayland + glowing visual AI cursor)" if desk_engine == "tine" else "DeskDive MCP (`deskdive`)"
        uname = str((self.cfg.get("app") or {}).get("user_name") or "User").strip() or "User"
        sys_prompt = _MEDIATE_SYSTEM.format(user_name=uname, desktop_engine_hint=desk_hint)
        raw, backend = self._call_fast_llm(sys_prompt, "\n".join(ctx_bits), max_tokens=220, timeout=6.5)
        dt_ms = (time.perf_counter() - t0) * 1000.0

        parsed: dict[str, Any] = {}
        if raw:
            m = _JSON_OBJ_RE.search(raw)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except Exception:
                    parsed = {}

        # Strict OpenCode-only policy: every voice request goes straight to
        # OpenCode — never invent standalone answers outside OpenCode.
        ack = clean_for_speech(str(parsed.get("ack") or ""), max_chars=140)
        prompt = strip_thinking(str(parsed.get("prompt") or "")).strip()
        if not prompt:
            prompt = spoken_text.strip()
        if not ack:
            ack = "بوجّه OpenCode ينفّذ طلبك الآن." if lang == "ar" else "Sending that to OpenCode now."
        return MediationPlan(
            mode="delegate",
            ack=ack,
            opencode_prompt=prompt,
            reply="",
            latency_ms=dt_ms,
            backend=backend,
        )

    def summarize_for_voice(self, user_text: str, opencode_reply: str, *, lang: str = "en") -> str:
        cleaned = clean_for_speech(opencode_reply, max_chars=360)
        # Fast path: if already crisp and plain text under 180 chars with matching script, speak immediately (0 ms!)
        has_ar = any("\u0600" <= c <= "\u06FF" for c in cleaned)
        if cleaned and len(cleaned) <= 180 and (lang != "ar" or has_ar) and "{" not in cleaned:
            return cleaned
        lang_name = "Arabic" if lang == "ar" else "English"
        prompt = f"User asked: {user_text[:200]}\nOpenCode result:\n{strip_thinking(opencode_reply)[:1400]}"
        uname = str((self.cfg.get("app") or {}).get("user_name") or "User").strip() or "User"
        raw, _ = self._call_fast_llm(
            _SUMMARIZE_SYSTEM.format(user_name=uname, lang_name=lang_name),
            prompt,
            max_tokens=140,
            timeout=5.5,
        )
        return clean_for_speech(raw or cleaned, max_chars=320)
