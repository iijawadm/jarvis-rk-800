"""Ultra-fast Voice Mediator between User Voice and OpenCode.

Smart triage rules (zero bloat, zero unnecessary chatter):
1. Instant <1 ms fast-path for greetings & casual small-talk (Arabic & English) —
   replies naturally right away with ZERO OpenCode call and ZERO "sending request..." ack!
2. Fast zero-thinking LLM triage (OFM fastest ~680ms -> Free-LLM auto:fast -> local Ollama think=false):
   - `chat`: casual conversation, greetings, quick general questions -> answer DIRECTLY & fast,
     NEVER forward to OpenCode and NEVER speak filler like "هيني أرسلت الطلب".
   - `delegate`: ONLY concrete tasks/actions (coding, file edits, searches, browser/desktop control,
     commands, multi-step work) -> sends a crisp prompt to the active OpenCode session
     (Dedicated "JARVIS RK 800" session by default, or Auto-Follow Active when enabled).
3. Summarizes long OpenCode replies concisely (under 220 chars) for snappy TTS output.
"""
from __future__ import annotations

import json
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

# Instant <1 ms conversational fast-path (no LLM call, no OpenCode clutter!)
_FAST_CHAT_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"^\s*(مرحبا|مرحباً|اهلا|أهلا|أهلاً|هلا|هاي|السلام\s+عليكم|سلام(?:\s+عليكم)?|يا\s+جارفيس|جارفيس)[!.,؟?\s]*$"),
        "أهلاً، معك. كيف أساعدك؟",
        "Hey, I'm here. What do you need?",
    ),
    (
        re.compile(r"^\s*(hi|hello|hey|yo|sup|hey\s+jarvis|jarvis|hello\s+jarvis)[!.,?\s]*$", re.I),
        "أهلاً، معك. كيف أساعدك؟",
        "Hey, I'm here. What do you need?",
    ),
    (
        re.compile(r"^\s*(كيفك|كيف\s+حالك|شو\s+أخبارك|شو\s+الأخبار|شلونك|اخبارك|أخبارك|عامل\s+إيه|عامل\s+ايه)[!.,؟?\s]*$"),
        "تمام والحمد لله. شو المطلوب؟",
        "Doing great. What's up?",
    ),
    (
        re.compile(r"^\s*(how\s+are\s+you|how'?s\s+it\s+going|what'?s\s+up)[!.,?\s]*$", re.I),
        "تمام والحمد لله. شو المطلوب؟",
        "Doing great. What's up?",
    ),
    (
        re.compile(r"^\s*(صباح\s+الخير|صباحو)[!.,؟?\s]*$"),
        "صباح النور! جاهز معك.",
        "Good morning! Ready when you are.",
    ),
    (
        re.compile(r"^\s*(مساء\s+الخير|مسا\s+الخير)[!.,؟?\s]*$"),
        "مساء النور! جاهز معك.",
        "Good evening! Ready when you are.",
    ),
    (
        re.compile(r"^\s*(شكراً|شكرا|يعطيك\s+العافية|يسلمو|تسلم|مشكور|ممتاز|تمام)[!.,؟?\s]*$"),
        "العفو، بأي وقت.",
        "Anytime.",
    ),
    (
        re.compile(r"^\s*(thanks?|thank\s+you|awesome|nice|great|cool|ok|okay)[!.,?\s]*$", re.I),
        "العفو، بأي وقت.",
        "Anytime.",
    ),
    (
        re.compile(r"^\s*(انت\s+سامعني|أنت\s+سامعني|سامعني|تسمعني|can\s+you\s+hear\s+me)[!.,؟?\s]*$", re.I),
        "نعم، سامعك بوضوح.",
        "Yes, loud and clear.",
    ),
]


def _match_instant_chat(text: str, lang: str) -> str:
    raw = (text or "").strip()
    if not raw or len(raw.split()) > 5:
        return ""
    is_ar = lang == "ar" or any("\u0600" <= c <= "\u06FF" for c in raw)
    for pat, ar_reply, en_reply in _FAST_CHAT_PATTERNS:
        if pat.match(raw):
            return ar_reply if is_ar else en_reply
    return ""


def strip_thinking(text: str) -> str:
    """Remove any <think>...</think> reasoning blocks completely."""
    if not text:
        return ""
    cleaned = _THINK_RE.sub("", text)
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[-1]
    return cleaned.strip()


def clean_for_speech(text: str, max_chars: int = 240) -> str:
    """Strip markdown, code blocks, and URLs so TTS sounds natural and fast."""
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


def _ofm_key() -> str:
    cfg_path = Path.home() / ".our-free-model/settings.json"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return str(data.get("forwardKey") or "").strip()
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


_MEDIATE_SYSTEM = """You are JARVIS, {user_name}'s fast voice companion sitting in front of OpenCode.
NO THINKING. Output ONLY valid JSON on a single line, nothing else.

DECIDE BETWEEN TWO MODES:
1. "chat" — Use for greetings, small talk, simple factual Q&A, quick advice, or opinions that do NOT require tools, files, terminal, code edits, web search, or controlling the computer.
   - "reply": Give a crisp, warm, natural 1-2 sentence spoken answer in the user's language (no robotic phrases like 'بالتأكيد'/'يا سيدي'/'sir').
   - "ack": ""
   - "prompt": ""
2. "delegate" — Use ONLY when the user asks you to ACT: write/edit/debug code, run commands, read/search files, open apps/URLs, search the web, control the desktop/browser, save to Obsidian, or continue a task in OpenCode.
   - "ack": Keep EMPTY "" for quick tasks, or max 2 words ("حاضر." / "On it.") — NEVER say "هيني أرسلت الطلب" or "sending to OpenCode"!
   - "prompt": A crystal-clear, faithful, self-contained instruction for OpenCode ({desktop_engine_hint} for UI/browser actions).
   - "reply": ""

JSON schema:
{{"mode":"chat"|"delegate","ack":"...","prompt":"...","reply":"..."}}"""

_SUMMARIZE_SYSTEM = """You are JARVIS speaking aloud to {user_name}. NO THINKING.
Summarize the OpenCode result into 1 crisp, natural spoken sentence in {lang_name}.
Rules: zero markdown, zero bullets, zero file paths, zero URLs, zero code, zero filler ('بالتأكيد'/'يا سيدي'/'sir')."""


class VoiceMediator:
    """Zero-thinking fast mediator: instant chat OR targeted OpenCode delegation."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    def _call_fast_llm(
        self,
        system: str,
        user_msg: str,
        *,
        max_tokens: int = 160,
        timeout: float = 4.5,
    ) -> tuple[str, str]:
        """Try Free-LLM auto:fast -> OFM fastest working model -> local Ollama (think=false)."""
        key = _free_llm_key()
        if key:
            payload: dict[str, Any] = {
                "model": "auto:fast",
                "temperature": 0.2,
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

        # Fast OFM fallback (verified ~680ms on port 18900)
        ofm_key = _ofm_key()
        if ofm_key:
            payload = {
                "model": "combo:recommended-free",
                "temperature": 0.2,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_msg},
                ],
            }
            req = urllib.request.Request(
                "http://127.0.0.1:18900/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {ofm_key}",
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
                    return cleaned, "ofm/combo:recommended-free"
            except Exception:
                pass

        # Fast offline fallback: local Ollama with think=false (zero thinking!)
        url = str(self.cfg.get("local", {}).get("url") or "http://127.0.0.1:11434").rstrip("/")
        model = str(self.cfg.get("local", {}).get("mediator_model") or "qwen3:4b")
        ol_payload = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.2, "num_predict": max_tokens, "num_ctx": 2048},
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
        laya_route: str = "",
    ) -> MediationPlan:
        t0 = time.perf_counter()

        # 0. Instant <1 ms fast-path for greetings & small talk (zero OpenCode clutter!)
        instant = _match_instant_chat(spoken_text, lang)
        if instant:
            return MediationPlan(
                mode="chat",
                ack="",
                opencode_prompt="",
                reply=instant,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                backend="instant-chat",
            )

        lang_hint = "Arabic" if lang == "ar" else "English"
        ctx_bits = [f"User language: {lang_hint}"]
        if laya_route:
            ctx_bits.append(f"Laya hint route: {laya_route}")
        if session_title:
            ctx_bits.append(f"Target OpenCode session: {session_title}")
        if session_tail:
            ctx_bits.append(f"Recent session context:\n{session_tail[:450]}")
        ctx_bits.append(f"User spoken message: {spoken_text.strip()}")

        desk_engine = str((self.cfg.get("app") or {}).get("desktop_engine") or "tine").strip().lower()
        desk_hint = (
            "Tine CLI (`tine`, zero-popup GNOME Wayland + glowing visual AI cursor)"
            if desk_engine == "tine"
            else "DeskDive MCP (`deskdive`)"
        )
        uname = str((self.cfg.get("app") or {}).get("user_name") or "User").strip() or "User"
        sys_prompt = _MEDIATE_SYSTEM.format(user_name=uname, desktop_engine_hint=desk_hint)
        raw, backend = self._call_fast_llm(sys_prompt, "\n".join(ctx_bits), max_tokens=160, timeout=4.5)
        dt_ms = (time.perf_counter() - t0) * 1000.0

        parsed: dict[str, Any] = {}
        if raw:
            m = _JSON_OBJ_RE.search(raw)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except Exception:
                    parsed = {}

        mode = str(parsed.get("mode") or "").strip().lower()
        reply = clean_for_speech(str(parsed.get("reply") or ""), max_chars=240)
        prompt = strip_thinking(str(parsed.get("prompt") or "")).strip()

        # Respect "chat" mode strictly -> direct fast spoken reply, NO OpenCode call!
        if mode == "chat" and reply:
            return MediationPlan(
                mode="chat",
                ack="",
                opencode_prompt="",
                reply=reply,
                latency_ms=dt_ms,
                backend=backend,
            )

        # If Laya said chat AND LLM returned plain text (no JSON), answer directly.
        if laya_route == "chat" and not parsed and raw and "{" not in raw:
            direct = clean_for_speech(raw, max_chars=240)
            if direct:
                return MediationPlan(
                    mode="chat",
                    ack="",
                    opencode_prompt="",
                    reply=direct,
                    latency_ms=dt_ms,
                    backend=backend,
                )

        # Delegate ONLY real action/task requests — NO verbose "هيني أرسلت الطلب" ack!
        ack = clean_for_speech(str(parsed.get("ack") or ""), max_chars=40)
        if not prompt:
            prompt = spoken_text.strip()
        return MediationPlan(
            mode="delegate",
            ack=ack,
            opencode_prompt=prompt,
            reply="",
            latency_ms=dt_ms,
            backend=backend,
        )

    def summarize_for_voice(self, user_text: str, opencode_reply: str, *, lang: str = "en") -> str:
        cleaned = clean_for_speech(opencode_reply, max_chars=220)
        has_ar = any("\u0600" <= c <= "\u06FF" for c in cleaned)
        if cleaned and len(cleaned) <= 170 and (lang != "ar" or has_ar) and "{" not in cleaned:
            return cleaned
        lang_name = "Arabic" if lang == "ar" else "English"
        prompt = f"User asked: {user_text[:180]}\nOpenCode result:\n{strip_thinking(opencode_reply)[:1200]}"
        uname = str((self.cfg.get("app") or {}).get("user_name") or "User").strip() or "User"
        raw, _ = self._call_fast_llm(
            _SUMMARIZE_SYSTEM.format(user_name=uname, lang_name=lang_name),
            prompt,
            max_tokens=110,
            timeout=4.0,
        )
        return clean_for_speech(raw or cleaned, max_chars=220)
