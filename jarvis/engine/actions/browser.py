"""Browser control + MolmoWeb-style autonomous web agent over Vivaldi Chrome DevTools (CDP).

Architecture:
- Connects to Vivaldi DevTools at http://127.0.0.1:9222 (never kills running windows;
  launches a dedicated debuggable Vivaldi profile if port 9222 is not open).
- Provides full Chrome DevTools primitives: tabs, navigate, read_page, accessibility_tree,
  capture_screenshot, click_text, click_xy, type_text, scroll, press_key.
- Autonomous `run_task(goal, router=...)`:
  * Extracts a compact MolmoWeb-style accessibility tree (numbered interactive elements
    with text, role, selector, and coordinates) + page summary.
  * Routes decision-making strictly through Jarvis's 3-tier Router:
      1. OpenCode Free Models -> 2. Free-LLM Auto Router -> 3. Local Ollama (LAST).
  * Optional: if an external MolmoWeb server is explicitly running at `molmoweb_url`,
    supports calling it first and falling back cleanly to Vivaldi CDP + Router.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .. import visual_cursor_js

CDP_HOST = "127.0.0.1"
CDP_PORT = 9222
CDP_BASE = f"http://{CDP_HOST}:{CDP_PORT}"
VIVALDI_FLATPAK_ID = "com.vivaldi.Vivaldi"
VIVALDI_PROFILE = str(Path.home() / ".local/share/vivaldi-mcp-profile")


def _http_json(path: str, timeout: float = 3.0) -> Any:
    req = urllib.request.Request(f"{CDP_BASE}{path}", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def is_connected(timeout: float = 1.0) -> bool:
    try:
        _http_json("/json/version", timeout=timeout)
        return True
    except Exception:
        return False


def ensure_browser(start_url: str = "about:blank", wait_s: float = 10.0) -> tuple[bool, str]:
    """Ensure a CDP-enabled Vivaldi instance is reachable on 127.0.0.1:9222."""
    if is_connected(timeout=1.0):
        return True, "Connected to Vivaldi DevTools."
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return False, "Flatpak is not available to launch Vivaldi."
    argv = [
        flatpak, "run", VIVALDI_FLATPAK_ID,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={VIVALDI_PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]
    try:
        subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"Could not launch Vivaldi: {exc}"

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if is_connected(timeout=0.8):
            return True, "Launched Vivaldi with DevTools enabled."
        time.sleep(0.35)
    return False, "Vivaldi launched, but DevTools port 9222 did not respond in time."


def list_tabs() -> tuple[bool, str, list[dict]]:
    """Return open page targets from CDP."""
    if not is_connected(timeout=1.5):
        return False, "Vivaldi DevTools is not running on port 9222.", []
    try:
        targets = _http_json("/json/list", timeout=3.0)
    except Exception as exc:
        return False, f"Could not list tabs: {exc}", []
    pages = [
        {
            "id": str(t.get("id", "")),
            "title": str(t.get("title", "") or "(untitled)"),
            "url": str(t.get("url", "")),
            "ws": str(t.get("webSocketDebuggerUrl", "")),
        }
        for t in targets
        if t.get("type") == "page" and not str(t.get("url", "")).startswith("chrome-extension://")
    ]
    if not pages:
        return True, "No browser tabs are open.", []
    preview = ", ".join(p["title"][:45] for p in pages[:4])
    more = f" (+{len(pages) - 4} more)" if len(pages) > 4 else ""
    return True, f"Open tabs ({len(pages)}): {preview}{more}.", pages


def _cdp_call(ws_url: str, method: str, params: dict | None = None, timeout: float = 8.0) -> dict:
    """Execute one CDP JSON-RPC command over WebSocket."""
    import websockets

    async def _run() -> dict:
        async with websockets.connect(
            ws_url, open_timeout=timeout, close_timeout=2, max_size=16 * 1024 * 1024
        ) as ws:
            req_id = 1
            await ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                rem = max(0.2, deadline - time.monotonic())
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                msg = json.loads(raw)
                if msg.get("id") == req_id:
                    return msg
            raise TimeoutError(f"CDP {method} timed out")

    return asyncio.run(_run())


def _active_tab() -> tuple[dict | None, str]:
    ok, msg, pages = list_tabs()
    if not ok:
        ok2, msg2 = ensure_browser()
        if not ok2:
            return None, msg2
        ok, msg, pages = list_tabs()
        if not ok:
            return None, msg
    if not pages:
        return None, "No active browser tab found."
    for p in pages:
        if p["url"].startswith(("http://", "https://")) and p["ws"]:
            return p, ""
    for p in pages:
        if p["ws"]:
            return p, ""
    return None, "No debuggable tab available."


def bring_to_front(tab: dict | None = None) -> None:
    """Bring the active Vivaldi tab visibly to the foreground via CDP."""
    if tab is None:
        tab, _ = _active_tab()
    if not tab:
        return
    try:
        tid = tab.get("id")
        if tid:
            urllib.request.urlopen(f"{CDP_BASE}/json/activate/{tid}", timeout=1.5).read()
    except Exception:
        pass
    try:
        if tab.get("ws"):
            _cdp_call(tab["ws"], "Page.bringToFront", {}, timeout=2.0)
    except Exception:
        pass


def show_virtual_cursor(
    *,
    x: float | None = None,
    y: float | None = None,
    selector: str = "",
    use_active_element: bool = False,
    label: str = "Looking here",
    mode: str = "look",
    click_ripple: bool = False,
) -> None:
    """Render Jarvis's purely-visual Virtual AI Cursor inside the live Vivaldi tab."""
    try:
        expr = visual_cursor_js.build_cdp_point_expr(
            x=x, y=y, selector=selector, use_active_element=use_active_element,
            label=label, mode=mode, click_ripple=click_ripple,
        )
        eval_js(expr)
    except Exception:
        pass


def open_url(url: str, new_tab: bool = True) -> tuple[bool, str]:
    """Open or navigate to a URL in Vivaldi via DevTools (always foreground & visible)."""
    url = str(url or "").strip()
    if not url:
        return False, "No URL provided."
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    ok, msg = ensure_browser(start_url=url if not is_connected() else "about:blank")
    if not ok:
        return False, msg

    if new_tab:
        try:
            encoded = urllib.parse.quote(url, safe=":/?&=%#")
            req = urllib.request.Request(f"{CDP_BASE}/json/new?{encoded}", method="PUT")
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if data.get("id"):
                bring_to_front({"id": data.get("id"), "ws": data.get("webSocketDebuggerUrl", "")})
                return True, f"Opened {url} in Vivaldi."
        except Exception:
            pass

    tab, err = _active_tab()
    if not tab:
        return False, err
    try:
        bring_to_front(tab)
        res = _cdp_call(tab["ws"], "Page.navigate", {"url": url})
        if res.get("error"):
            return False, f"Navigation error: {res['error']}"
        return True, f"Navigated to {url} in Vivaldi."
    except Exception as exc:
        return False, f"Could not navigate: {exc}"


def eval_js(expression: str) -> tuple[bool, str, Any]:
    """Evaluate a JS expression in the active Vivaldi tab via CDP Runtime.evaluate."""
    tab, err = _active_tab()
    if not tab:
        return False, err, None
    try:
        res = _cdp_call(
            tab["ws"],
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=8.0,
        )
    except Exception as exc:
        return False, f"DevTools eval failed: {exc}", None

    if res.get("error"):
        return False, f"CDP error: {res['error']}", None
    result = (res.get("result") or {}).get("result") or {}
    if (res.get("result") or {}).get("exceptionDetails"):
        desc = result.get("description") or "JavaScript exception"
        return False, desc[:200], None
    return True, "ok", result.get("value")


def capture_screenshot() -> tuple[bool, str, str]:
    """Capture a base64 PNG screenshot of the active Vivaldi tab via CDP."""
    tab, err = _active_tab()
    if not tab:
        return False, err, ""
    try:
        res = _cdp_call(tab["ws"], "Page.captureScreenshot", {"format": "png"}, timeout=10.0)
        b64 = (res.get("result") or {}).get("data") or ""
        if not b64:
            return False, "Empty screenshot from Vivaldi CDP.", ""
        return True, "Captured tab screenshot.", str(b64)
    except Exception as exc:
        return False, f"Screenshot failed: {exc}", ""


def click_xy(x: float, y: float) -> tuple[bool, str]:
    """Dispatch a real mouse click at viewport (x, y) via CDP Input.dispatchMouseEvent."""
    tab, err = _active_tab()
    if not tab:
        return False, err
    try:
        x_f, y_f = float(x), float(y)
        bring_to_front(tab)
        show_virtual_cursor(x=x_f, y=y_f, label="Clicking", mode="click", click_ripple=True)
        time.sleep(0.12)
        _cdp_call(tab["ws"], "Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x_f, "y": y_f,
        })
        _cdp_call(tab["ws"], "Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x_f, "y": y_f, "button": "left", "clickCount": 1,
        })
        _cdp_call(tab["ws"], "Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x_f, "y": y_f, "button": "left", "clickCount": 1,
        })
        return True, f"Clicked at ({round(x_f)}, {round(y_f)})."
    except Exception as exc:
        return False, f"Click failed: {exc}"


def scroll(delta_y: int = 500) -> tuple[bool, str]:
    """Scroll the active page vertically via CDP."""
    tab, err = _active_tab()
    if not tab:
        return False, err
    try:
        bring_to_front(tab)
        direction = "down" if int(delta_y) > 0 else "up"
        show_virtual_cursor(label=f"Scrolling {direction}", mode="scroll")
        _cdp_call(tab["ws"], "Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": 400, "y": 300, "deltaX": 0, "deltaY": int(delta_y),
        })
        return True, f"Scrolled {direction}."
    except Exception as exc:
        return False, f"Scroll failed: {exc}"


def press_key(key: str) -> tuple[bool, str]:
    """Send a keyboard key press (Enter, Escape, Tab, ArrowDown, etc.) via CDP."""
    tab, err = _active_tab()
    if not tab:
        return False, err
    key = str(key or "Enter")
    key_codes = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, "ArrowDown": 40, "ArrowUp": 38}
    vk = key_codes.get(key, 0)
    try:
        _cdp_call(tab["ws"], "Input.dispatchKeyEvent", {
            "type": "keyDown", "key": key, "windowsVirtualKeyCode": vk,
        })
        _cdp_call(tab["ws"], "Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key, "windowsVirtualKeyCode": vk,
        })
        return True, f"Pressed {key}."
    except Exception as exc:
        return False, f"Key press failed: {exc}"


def read_page(max_chars: int = 1200) -> tuple[bool, str]:
    """Read the active tab's title, URL, and visible text excerpt."""
    js = (
        "JSON.stringify({"
        "title: document.title || '',"
        "url: location.href || '',"
        f"text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, {int(max_chars)})"
        "})"
    )
    ok, msg, val = eval_js(js)
    if not ok:
        return False, msg
    try:
        info = json.loads(str(val or "{}"))
    except json.JSONDecodeError:
        return False, "Could not read page content."
    title = info.get("title") or "(untitled)"
    url = info.get("url") or ""
    text = info.get("text") or ""
    return True, f"Tab: {title} ({url}). Content: {text[:max_chars]}"


def accessibility_snapshot(max_items: int = 35) -> tuple[bool, dict]:
    """Extract MolmoWeb-style compact page snapshot: URL, title, text, and numbered interactive elements."""
    js = f"""
    JSON.stringify((() => {{
      const els = Array.from(document.querySelectorAll(
        'a,button,input,textarea,select,[role="button"],[role="link"],[role="textbox"]'
      ));
      const items = [];
      for (const el of els) {{
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.top > window.innerHeight * 1.5) continue;
        const label = (
          el.innerText || el.value || el.getAttribute('aria-label') ||
          el.getAttribute('placeholder') || el.getAttribute('name') || ''
        ).replace(/\\s+/g, ' ').trim().slice(0, 60);
        if (!label && el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') continue;
        items.push({{
          idx: items.length + 1,
          tag: el.tagName.toLowerCase(),
          type: el.getAttribute('type') || '',
          label: label,
          href: (el.getAttribute('href') || '').slice(0, 100),
          x: Math.round(r.left + r.width / 2),
          y: Math.round(r.top + r.height / 2),
        }});
        if (items.length >= {int(max_items)}) break;
      }}
      return {{
        title: document.title || '',
        url: location.href || '',
        text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 900),
        elements: items,
      }};
    }})())
    """
    ok, msg, val = eval_js(js)
    if not ok:
        return False, {"error": msg}
    try:
        return True, json.loads(str(val or "{}"))
    except json.JSONDecodeError:
        return False, {"error": "Invalid accessibility snapshot JSON"}


def click_text(target: str) -> tuple[bool, str]:
    """Click the first visible button, link, or element matching target text or CSS selector."""
    target = str(target or "").strip()
    if not target:
        return False, "Specify what element or text to click."
    bring_to_front()
    js = f"""
    (() => {{
      const q = {json.dumps(target)};
      const ql = q.toLowerCase();
      let el = null;
      try {{ el = document.querySelector(q); }} catch (e) {{}}
      if (!el) {{
        const candidates = Array.from(document.querySelectorAll('a,button,[role="button"],input[type="submit"],summary,label'));
        el = candidates.find(c => (c.innerText || c.value || c.getAttribute('aria-label') || '').trim().toLowerCase().includes(ql));
      }}
      if (!el) return "NOT_FOUND";
      el.scrollIntoView({{block: 'center'}});
      const r = el.getBoundingClientRect();
      el.click();
      return JSON.stringify({{ok: true, text: (el.innerText || el.value || el.tagName).trim().slice(0, 60), x: r.left + r.width/2, y: r.top + r.height/2}});
    }})()
    """
    ok, msg, val = eval_js(js)
    if not ok:
        return False, msg
    s = str(val or "")
    if s.startswith("{"):
        try:
            info = json.loads(s)
            show_virtual_cursor(
                x=info.get("x"), y=info.get("y"),
                label=f"Clicked {info.get('text') or target}"[:40],
                mode="click", click_ripple=True,
            )
            return True, f"Clicked {info.get('text') or target}."
        except ValueError:
            pass
    return False, f"Could not find clickable element matching '{target}'."


def type_text(text: str, selector: str = "", submit: bool = False) -> tuple[bool, str]:
    """Focus an input (by CSS selector or first visible search/text input) and enter text."""
    text = str(text or "")
    bring_to_front()
    show_virtual_cursor(
        selector=selector, use_active_element=not selector,
        label=f"Typing: {text[:24]}", mode="type",
    )
    js = f"""
    (() => {{
      const sel = {json.dumps(selector)};
      const val = {json.dumps(text)};
      const submit = {json.dumps(bool(submit))};
      let el = null;
      if (sel) {{
        try {{ el = document.querySelector(sel); }} catch (e) {{}}
      }}
      if (!el) {{
        el = document.activeElement;
        if (!el || !['INPUT', 'TEXTAREA'].includes(el.tagName)) {{
          el = document.querySelector('input[type="search"],input[name="q"],input[type="text"],textarea,[contenteditable="true"]');
        }}
      }}
      if (!el) return "NOT_FOUND";
      el.focus();
      if ('value' in el) {{
        const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set
          || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
        if (setter) setter.call(el, val); else el.value = val;
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
      }} else {{
        el.innerText = val;
      }}
      if (submit && el.form) {{
        el.form.submit();
      }} else if (submit) {{
        el.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }}));
      }}
      return "TYPED";
    }})()
    """
    ok, msg, val = eval_js(js)
    if not ok:
        return False, msg
    if str(val) == "TYPED":
        return True, f"Typed '{text[:60]}' in Vivaldi."
    return False, "No text input field found on the active page."


# ---------------------------------------------------------------------------
# MolmoWeb-style autonomous browser agent loop (3-tier Router + Vivaldi CDP)
# ---------------------------------------------------------------------------
def _parse_agent_json(raw: str) -> dict | None:
    text = str(raw or "").strip()
    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def run_task(
    goal: str,
    *,
    router=None,
    max_steps: int = 5,
    cancel: threading.Event | None = None,
) -> tuple[bool, str, list[str]]:
    """Run an autonomous MolmoWeb-style multi-step task in Vivaldi via CDP.

    Decision routing strictly respects Jarvis's 3-tier priority:
      1. OpenCode Free Models -> 2. Free-LLM Auto Router -> 3. Local Ollama (LAST).
    """
    goal = str(goal or "").strip()
    if not goal:
        return False, "Tell me what you want me to do in the browser.", []
    if router is None:
        return False, "Browser agent requires an active AI router.", []

    ok_b, msg_b = ensure_browser(start_url="about:blank", wait_s=10.0)
    if not ok_b:
        return False, msg_b, []

    trace: list[str] = []
    for step in range(1, max(1, min(8, int(max_steps))) + 1):
        if cancel is not None and cancel.is_set():
            return False, "Browser task cancelled.", trace

        ok_s, snap = accessibility_snapshot(max_items=30)
        if not ok_s:
            return False, f"Could not inspect browser page: {snap.get('error')}", trace

        els_lines = "\n".join(
            f"[{e['idx']}] <{e['tag']}> {e['label']!r} at ({e['x']},{e['y']})"
            + (f" href={e['href']}" if e.get("href") else "")
            for e in snap.get("elements", [])
        )
        history_str = "\n".join(f"- {t}" for t in trace[-5:]) or "(none yet)"
        prompt = (
            "You are Jarvis's autonomous Vivaldi browser agent (MolmoWeb-style).\n"
            f"GOAL: {goal}\n"
            f"STEP: {step}/{max_steps}\n"
            f"CURRENT URL: {snap.get('url', '')}\n"
            f"TITLE: {snap.get('title', '')}\n"
            f"VISIBLE TEXT EXCERPT: {snap.get('text', '')[:500]}\n"
            f"INTERACTIVE ELEMENTS:\n{els_lines or '(none)'}\n"
            f"PREVIOUS ACTIONS:\n{history_str}\n\n"
            "Reply with ONLY a single JSON object (no markdown, no extra text) choosing ONE action:\n"
            '  {"action":"navigate","url":"https://..."}\n'
            '  {"action":"click_idx","idx":1}\n'
            '  {"action":"click_text","target":"..."}\n'
            '  {"action":"type","text":"...","submit":true}\n'
            '  {"action":"scroll","delta_y":500}\n'
            '  {"action":"press_key","key":"Enter"}\n'
            '  {"action":"done","summary":"Concise 1-sentence answer for the user"}\n'
            "If the goal is already answered on the current page, choose action 'done' immediately."
        )

        # Routes strictly: 1. OpenCode Free Models -> 2. Free-LLM Auto Router -> 3. Local Ollama
        reply = router.answer(prompt, lang="en", cancel=cancel, save_history=False)
        if not reply.ok:
            return False, f"Browser agent could not plan step {step}: {reply.error}", trace

        act = _parse_agent_json(reply.text)
        if not act or not act.get("action"):
            trace.append(f"step {step} ({reply.source}): unparsed -> done")
            return True, reply.text.strip()[:260], trace

        kind = str(act.get("action")).lower()
        if kind == "done":
            summary = str(act.get("summary") or "Browser task completed.").strip()
            trace.append(f"step {step} ({reply.source}): done")
            return True, summary, trace

        if kind == "navigate":
            url = str(act.get("url") or "").strip()
            ok_a, res_a = open_url(url, new_tab=False)
            trace.append(f"step {step} ({reply.source}): navigate {url} -> {ok_a}")
            time.sleep(1.8)
        elif kind == "click_idx":
            idx = int(act.get("idx") or 0)
            match = next((e for e in snap.get("elements", []) if e["idx"] == idx), None)
            if match:
                ok_a, res_a = click_xy(match["x"], match["y"])
                trace.append(f"step {step} ({reply.source}): click [{idx}] {match['label']!r} -> {ok_a}")
            else:
                ok_a, res_a = False, f"element [{idx}] not found"
                trace.append(f"step {step} ({reply.source}): click [{idx}] missing")
            time.sleep(1.2)
        elif kind == "click_text":
            target = str(act.get("target") or "")
            ok_a, res_a = click_text(target)
            trace.append(f"step {step} ({reply.source}): click_text {target!r} -> {ok_a}")
            time.sleep(1.2)
        elif kind == "type":
            ok_a, res_a = type_text(
                str(act.get("text") or ""),
                selector=str(act.get("selector") or ""),
                submit=bool(act.get("submit", True)),
            )
            trace.append(f"step {step} ({reply.source}): type -> {ok_a}")
            time.sleep(1.5)
        elif kind == "scroll":
            ok_a, res_a = scroll(int(act.get("delta_y") or 500))
            trace.append(f"step {step} ({reply.source}): scroll -> {ok_a}")
            time.sleep(0.7)
        elif kind == "press_key":
            ok_a, res_a = press_key(str(act.get("key") or "Enter"))
            trace.append(f"step {step} ({reply.source}): key -> {ok_a}")
            time.sleep(0.8)
        else:
            trace.append(f"step {step}: unknown action {kind}")
            break

    ok_r, msg_r = read_page(max_chars=300)
    return True, (msg_r if ok_r else "Completed browser steps."), trace
