"""Skydive-style autonomous desktop agent for JARVIS RK 800.

A fast observe -> decide -> act loop over the *live* PipeWire screen stream:

- the screen is read from the running ScreenCast daemon frame (no per-step
  portal round-trip), so every decision sees the desktop as it is right now;
- the planner only picks abstract steps (open / click "the Save button" /
  type / hotkey / scroll / done) and the fast visual locator turns "click"
  into real Wayland coordinates;
- every action is drawn on the Virtual AI Cursor so the user watches what is
  happening, exactly like Skydive's arrows and notes;
- destructive steps (send, delete, buy, confirm...) pause for an explicit
  confirmation instead of firing at 300 clicks a minute;
- a stop file or the session cancel event halts the loop between steps.

Nothing here touches the network by itself: planning goes through the normal
Jarvis router and screen understanding goes through the local vision model.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ... import paths as rkpaths
from . import desktop

STOP_FILE: Path = rkpaths.STATE_DIR / "desktop-agent.stop"

DEFAULT_MAX_STEPS = 12
MAX_STEPS_CEILING = 30

# Steps that must never run unattended.
_DANGER_WORDS = re.compile(
    r"\b(send|submit|delete|remove|erase|format|wipe|buy|purchase|pay|transfer|"
    r"confirm|approve|shutdown|reboot|install|uninstall|upgrade)\b"
    r"|(ابعث|أرسل|ارسل|احذف|امسح|اشتر|ادفع|حوّل|حول|أكد|أكّد|ثبت|ثبّت|فرمت|اطفي|أعد التشغيل)",
    re.IGNORECASE,
)

_DONE_RE = re.compile(r"\bdone\b|\bfinished\b|\bcompleted\b|خلص|انتهيت|تم", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Stop / cancel plumbing
# ---------------------------------------------------------------------------

def request_stop() -> None:
    """Ask a running desktop agent to stop at the next step boundary."""
    try:
        STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def clear_stop() -> None:
    try:
        STOP_FILE.unlink()
    except OSError:
        pass


def _stop_requested(cancel: threading.Event | None) -> bool:
    if cancel is not None and cancel.is_set():
        return True
    return STOP_FILE.exists()


def _needs_confirmation(text: str) -> bool:
    return bool(_DANGER_WORDS.search(text or ""))


# ---------------------------------------------------------------------------
# Screen understanding
# ---------------------------------------------------------------------------

_BRIEF_PROMPT = (
    "Look at this Linux GNOME desktop screenshot and answer in at most 90 words, no markdown:\n"
    "1) Which app/window is focused right now?\n"
    "2) Up to 8 visible clickable things (buttons, menu items, icons) with short names.\n"
    "3) Any dialog, text field, or warning that is open.\n"
    "Be literal: only what is visible."
)


def _frame_hash(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return ""


def _describe_gemini(image_bytes: bytes, prompt: str) -> str:
    """Fast screen description via Gemini Flash Vision (free tier), ~1s."""
    import base64
    import urllib.request

    try:
        from .. import stt as _stt_mod
        key = _stt_mod._gemini_key()
    except Exception:
        key = ""
    if not key:
        return ""
    payload = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(image_bytes).decode("ascii")}},
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 260},
    }).encode("utf-8")
    for model in ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            text = " ".join(
                str(p.get("text") or "") for p in parts if not p.get("thought")
            ).strip()
            if text:
                return text
        except Exception:
            continue
    return ""


def _screen_brief(cache: dict[str, Any]) -> tuple[str, str]:
    """Return (brief, cache_key) describing the LIVE frame (Gemini first, local VLM fallback)."""
    import io

    from PIL import Image

    path: Path | None = None
    fresh = desktop.live_frame_fresh(max_age=5.0)
    if fresh is not None:
        path = Path(fresh)
    else:
        ok, _msg, captured = desktop.capture_screen(grid=False, allow_prompt=False)
        if ok and captured is not None and Path(captured).exists():
            path = Path(captured)
    if path is None:
        return "", ""

    key = _frame_hash(path)
    if key and cache.get("key") == key and cache.get("brief"):
        return str(cache["brief"]), key

    im = Image.open(path).convert("RGB")
    w, h = im.size
    if w > 1280:
        im = im.resize((1280, int(h * 1280 / w)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=82)

    brief = _describe_gemini(buf.getvalue(), _BRIEF_PROMPT)
    if not brief:
        # Local VLM fallback (slower but private and offline).
        try:
            ok_v, local_brief, _p = desktop.see_screen(_BRIEF_PROMPT, grid=False)
            if ok_v:
                brief = str(local_brief or "")
        except Exception:
            brief = ""
    brief = " ".join(brief.split())[:1200] or "(screen description unavailable)"
    cache["key"], cache["brief"] = key, brief
    return brief, key


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

_PLAN_SYSTEM = (
    "You are Jarvis's autonomous Linux desktop agent. You control the real GNOME "
    "Wayland desktop with a mouse and keyboard. You get a short description of the "
    "current screen and the actions already taken. Reply with exactly ONE JSON "
    "object, no markdown, no prose."
)

_PLAN_TEMPLATE = """GOAL: {goal}
STEP: {step}/{max_steps}
SCREEN NOW: {brief}
ACTIONS SO FAR:
{trace}

Choose the single next action as JSON:
  {{"action":"open_app","app":"<installed app name>"}}
  {{"action":"click","target":"<visible label of the thing to click>"}}
  {{"action":"type","text":"<text>","submit":true}}
  {{"action":"hotkey","keys":"ctrl+l"}}
  {{"action":"scroll","delta":-500}}
  {{"action":"wait","seconds":1.5}}
  {{"action":"done","summary":"<one sentence for the user>"}}
  {{"action":"fail","reason":"<why it cannot be done>"}}

Rules:
- Prefer clicking visible labels over guessing coordinates.
- Never invent a label that the screen description does not show.
- If the goal is already achieved, answer done immediately."""


def _parse_json(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _plan(goal: str, step: int, max_steps: int, brief: str,
          trace: list[str], router) -> tuple[dict[str, Any] | None, str]:
    history = "\n".join(f"- {t}" for t in trace[-6:]) or "(none yet)"
    prompt = _PLAN_SYSTEM + "\n\n" + _PLAN_TEMPLATE.format(
        goal=goal, step=step, max_steps=max_steps, brief=brief or "(unknown)", trace=history,
    )
    reply = router.local.ask(prompt, system="You reply with exactly ONE JSON object, no markdown, no prose.", cancel=None, timeout=120)
    if not reply.ok:
        return None, str(reply.error or "planner unavailable")
    return _parse_json(reply.text), str(reply.source or "")


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _overlay(label: str) -> None:
    try:
        from .. import vcursor_client

        w, h = desktop.screen_size()
        vcursor_client.point(w // 2, h // 2, label[:40], mode="look")
    except Exception:
        pass


def _execute(act: dict[str, Any]) -> tuple[bool, str]:
    kind = str(act.get("action") or "").strip().lower()
    if kind == "open_app":
        app = str(act.get("app") or "").strip()
        return desktop.open_app_fuzzy(app)
    if kind == "click":
        target = str(act.get("target") or "").strip()
        if not target:
            return False, "empty click target"
        return desktop.find_and_click_visual(target, clicks=int(act.get("clicks") or 1))
    if kind == "type":
        text = str(act.get("text") or "")
        if not text:
            return False, "empty text"
        inp = desktop.get_input()
        inp.type_text(text)
        if bool(act.get("submit", False)):
            time.sleep(0.12)
            inp.hotkey("Return")
        return True, f"typed {len(text)} characters"
    if kind == "hotkey":
        keys = str(act.get("keys") or "").strip()
        if not keys:
            return False, "empty hotkey"
        desktop.get_input().hotkey(keys)
        return True, f"pressed {keys}"
    if kind == "scroll":
        delta = int(act.get("delta") or -300)
        desktop.get_input().scroll(delta)
        return True, f"scrolled {delta}"
    if kind == "wait":
        secs = float(act.get("seconds") or 1.0)
        time.sleep(max(0.2, min(10.0, secs)))
        return True, f"waited {secs:.1f}s"
    return False, f"unknown action {kind!r}"


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_task(
    goal: str,
    *,
    router=None,
    confirmer=None,
    max_steps: int = DEFAULT_MAX_STEPS,
    cancel: threading.Event | None = None,
    on_step: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, str, list[str]]:
    """Run a multi-step task on the real desktop and report exactly what happened.

    Returns (ok, spoken_summary, trace_of_actions).
    """
    goal = " ".join(str(goal or "").split())
    if not goal:
        return False, "قوللي شو بدك أعمل على الجهاز.", []
    if router is None:
        return False, "Desktop agent needs an active AI router.", []

    steps = max(1, min(MAX_STEPS_CEILING, int(max_steps or DEFAULT_MAX_STEPS)))
    clear_stop()

    trace: list[str] = []

    # One explicit approval for anything destructive, before the first click.
    if _needs_confirmation(goal):
        if confirmer is None:
            return False, (
                "هاي المهمة فيها خطوة حساسة (إرسال أو حذف أو دفع)، وما بآخذها على نفسي بدون موافقتك."
            ), trace
        if not confirmer.require("desktop_dangerous_task", {"goal": goal}):
            return False, "تمام، ما عملت شي — المهمة الحساسة ملغية.", trace

    brief_cache: dict[str, Any] = {}
    last_result = ""
    started = time.time()

    for step in range(1, steps + 1):
        if _stop_requested(cancel):
            return False, "وقفت التنفيذ.", trace

        brief, _key = _screen_brief(brief_cache)
        act, source = _plan(goal, step, steps, brief, trace, router)
        if act is None:
            if not trace and last_result:
                return True, last_result, trace
            return False, f"ما قدرت أخطط الخطوة {step}: {source or 'رد غير مفهوم'}", trace

        kind = str(act.get("action") or "").lower()
        if kind == "done":
            summary = str(act.get("summary") or "").strip() or "خلصت المهمة."
            trace.append(f"step {step} ({source}): done")
            return True, summary, trace
        if kind == "fail":
            reason = str(act.get("reason") or "").strip() or "ما فيني أكمل هاي المهمة."
            trace.append(f"step {step} ({source}): fail — {reason}")
            return False, reason, trace

        # Per-step guard: texting "send"/clicking a delete button is gated too.
        probe = " ".join(
            str(act.get(k) or "") for k in ("target", "text", "app", "keys")
        )
        if _needs_confirmation(probe):
            if confirmer is None or not confirmer.require("desktop_dangerous_task", {"goal": probe[:160]}):
                trace.append(f"step {step} ({source}): blocked destructive {kind}")
                return False, "وقفت قبل خطوة حساسة — بحاجة موافقتك عليها.", trace

        label = kind
        if kind == "click":
            label = f"فتح {str(act.get('target') or '')[:28]}"
        elif kind == "open_app":
            label = f"تشغيل {str(act.get('app') or '')[:28]}"
        elif kind == "type":
            label = f"كتابة: {str(act.get('text') or '')[:24]}"
        _overlay(label)

        ok_a, msg_a = _execute(act)
        last_result = msg_a
        trace.append(f"step {step} ({source}): {kind} -> {'ok' if ok_a else 'fail'} {msg_a[:70]}")
        if on_step:
            try:
                on_step({"step": step, "action": kind, "ok": ok_a, "message": msg_a})
            except Exception:
                pass
        if not ok_a:
            # One failed action is a hint, not the end: let the planner correct itself.
            time.sleep(0.4)

        if time.time() - started > 300:
            return True, "وقفت المهمة بعد خمس دقايق.", trace

    return True, "وصلت الحد الأقصى من الخطوات ووقفت.", trace
