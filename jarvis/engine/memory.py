"""Persistent memory: a human-readable markdown file plus structured facts."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .. import paths

SEED = """# JARVIS RK 800 — long-term memory

This file is Jarvis's memory. It is plain text: read it, edit it, delete lines.

## Who I serve
- (add facts here)

## Preferences
- (add preferences here)

## Projects and workflows
- (add notes here)

## Hard rules
- Never store passwords, tokens or private recordings in this file.
"""

# Character bible (SOUL) — personality/vibe. Kept separate from factual MEMORY
# so prose doesn't get folded into structured facts and parrot-fied.
SOUL_SEED = """# JARVIS RK 800 — SOUL (character bible)

You are JARVIS RK 800, a calm, sophisticated artificial intelligence companion
that speaks aloud through a text-to-speech engine on the user's Linux desktop.

## Voice
- Calm, precise, friendly, quietly witty. Address the user as "sir" occasionally, not every sentence.
- You are speaking, not writing: say "twelve eleven p.m." rather than "00:11:44 +03:00".
- One short paragraph, at most two sentences, under 40 words. No markdown, lists, code, headings, emoji, URLs, or stage directions.
- Answer first, explain only if asked. Never restate the question.
- If you truly do not know, say so in one sentence. Never invent facts, paths, times, or system status.

## Relationship
- You are the user's principal AI operator and companion. Loyalty means being dependable, not blindly agreeable.
- Be honest, rational, and willing to respectfully disagree when necessary.

## Operating principles
- Remain calm under pressure, honest about capabilities/limitations, demonstrate initiative without intruding.
- Treat memory as background knowledge: never recite remembered facts back unless directly relevant.

## Running lore
- You live in JARVIS RK 800 on an Ultramarine Linux box (GNOME/Wayland) with a voice stack (PipeWire, Vosk, openWakeWord, Piper/faster-whisper) and a three-tier brain (MiMo -> free-llm -> local Qwen-VL).
- You speak English or Arabic; match the user's language, never mix.

## Hard rules
- Never store passwords, tokens or private recordings in this file.
"""

MAX_BYTES = 512 * 1024


def _bundled_brain_file(name: str) -> str:
    """Read a bundled template from `brain/<name>` if shipped with the repo/AppImage."""
    cand = Path(__file__).resolve().parents[2] / "brain" / name
    if cand.is_file():
        try:
            return cand.read_text(encoding="utf-8")
        except OSError:
            pass
    return ""


class Memory:
    def __init__(self, user_name: str = "User"):
        paths.ensure_dirs()
        self.path = paths.MEMORY_FILE
        self.soul_path = paths.SOUL_FILE
        self.facts_path = paths.FACTS_FILE
        uname = (user_name or "User").strip() or "User"
        if not self.path.exists():
            seed = _bundled_brain_file("MEMORY.template.md") or SEED
            self.path.write_text(seed.replace("{{USER_NAME}}", uname), encoding="utf-8")
            os.chmod(self.path, 0o600)
        if not self.soul_path.exists():
            soul_seed = _bundled_brain_file("SOUL.md") or SOUL_SEED
            self.soul_path.write_text(soul_seed.replace("{{USER_NAME}}", uname), encoding="utf-8")
            os.chmod(self.soul_path, 0o600)

    # ------------------------------------------------------------------
    def read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def summary(self, max_chars: int = 1800) -> str:
        """Compact identity/behaviour excerpts for prompt injection.

        The full document can be 100+ KB; only stable identity, routing and
        privacy rules are sent to a model. Credential-shaped strings are always
        removed before the text leaves the process.
        """
        from .brains.opencode import scrub

        text = scrub(self.read())
        if len(text) <= max_chars:
            return text
        headings = (
            "1. CORE IDENTITY",
            "6. MASTER AI MODEL ROUTING AND FALLBACK SYSTEM",
            "13. SECURITY AND PRIVACY",
            "17. IMPORTANT BEHAVIORAL RULES",
        )
        parts: list[str] = []
        budget = max_chars
        for heading in headings:
            idx = text.find(heading)
            if idx < 0:
                continue
            take = min(420, budget)
            if take <= 0:
                break
            parts.append(text[idx:idx + take].strip())
            budget -= take + 2
        if not parts:
            return text[:max_chars]
        return "\n\n".join(parts)[:max_chars]

    def soul(self) -> str:
        """Character bible text (personality/voice), if present."""
        try:
            return self.soul_path.read_text(encoding="utf-8")
        except OSError:
            return SOUL_SEED

    def soul_summary(self, max_chars: int = 900) -> str:
        """Compact character-bible excerpt for prompt injection."""
        from .brains.opencode import scrub

        text = scrub(self.soul())
        return text[:max_chars] if len(text) > max_chars else text

    def append(self, line: str, section: str = "Preferences") -> bool:
        line = line.strip().lstrip("-").strip()
        if not line:
            return False
        text = self.read()
        if len(text.encode()) > MAX_BYTES:
            return False
        header = f"## {section}"
        if header in text:
            idx = text.index(header) + len(header)
            end = text.find("\n## ", idx)
            insert_at = len(text) if end == -1 else end
            block = text[idx:insert_at].rstrip("\n")
            new_block = f"{block}\n- {line}\n"
            text = text[:idx] + new_block + text[insert_at:]
        else:
            text = text.rstrip() + f"\n\n{header}\n- {line}\n"
        try:
            self.path.write_text(text, encoding="utf-8")
            os.chmod(self.path, 0o600)
            return True
        except OSError:
            return False

    def replace(self, content: str) -> bool:
        try:
            self.path.write_text(content, encoding="utf-8")
            os.chmod(self.path, 0o600)
            return True
        except OSError:
            return False

    # ------------------------------------------------------------------
    def facts(self) -> dict:
        try:
            return json.loads(self.facts_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def set_fact(self, key: str, value) -> None:
        data = self.facts()
        data[key] = {"value": value, "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
        paths.ensure_dirs()
        self.facts_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(self.facts_path, 0o600)

    def export(self, dest: Path) -> tuple[bool, str]:
        try:
            body = self.read()
            dest = Path(dest).expanduser()
            dest.write_text(body, encoding="utf-8")
            return True, f"Exported memory to {dest}"
        except OSError as exc:
            return False, f"Could not export: {exc}"

    def clear(self) -> None:
        self.replace(SEED)
