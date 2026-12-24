"""Holographic RK-800 Virtual AI Cursor overlay injected into live browser tabs.

Purely visual (`pointer-events: none !important`, Shadow DOM isolated) — never
steals, blocks, or hijacks the user's real mouse or keyboard. Shows exactly where
Jarvis is looking, clicking, typing, scrolling, or reading on any live page.
"""
from __future__ import annotations

import json

# Shared Shadow-DOM virtual cursor bootstrap & controller (idempotent).
_CURSOR_ENGINE_JS = r"""
function ensureJarvisCursor() {
  if (window.__jarvisVCursor && document.getElementById('__jarvis_vcursor_host')) {
    return window.__jarvisVCursor;
  }
  const existing = document.getElementById('__jarvis_vcursor_host');
  if (existing) existing.remove();

  const host = document.createElement('div');
  host.id = '__jarvis_vcursor_host';
  host.style.cssText = [
    'position:fixed', 'inset:0', 'width:100vw', 'height:100vh',
    'pointer-events:none', 'z-index:2147483647', 'overflow:hidden',
    'background:transparent', 'border:0', 'margin:0', 'padding:0'
  ].join('!important;') + '!important;';

  const shadow = host.attachShadow({ mode: 'open' });
  shadow.innerHTML = `
    <style>
      :host { all: initial; pointer-events: none !important; }
      .jv-layer {
        position: fixed; inset: 0; pointer-events: none;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Vazirmatn", system-ui, sans-serif;
        opacity: 0; transition: opacity 220ms ease;
      }
      .jv-layer.visible { opacity: 1; }

      /* Neon RK-800 target highlight frame */
      .jv-box {
        position: fixed; left: 0; top: 0; width: 0; height: 0;
        border-radius: 10px;
        border: 2px solid var(--jv-color, #00F0FF);
        background: color-mix(in srgb, var(--jv-color, #00F0FF) 10%, transparent);
        box-shadow: 0 0 0 1px rgba(255,255,255,0.22) inset,
                    0 0 20px color-mix(in srgb, var(--jv-color, #00F0FF) 48%, transparent);
        opacity: 0;
        transition: left 240ms cubic-bezier(0.22,1,0.36,1),
                    top 240ms cubic-bezier(0.22,1,0.36,1),
                    width 240ms cubic-bezier(0.22,1,0.36,1),
                    height 240ms cubic-bezier(0.22,1,0.36,1),
                    opacity 180ms ease;
        pointer-events: none;
      }
      .jv-box.show { opacity: 1; }

      /* Virtual pointer arrow + floating status pill */
      .jv-ptr {
        position: fixed; left: 0; top: 0;
        transform: translate3d(48vw, 32vh, 0);
        transition: transform 280ms cubic-bezier(0.22, 1, 0.36, 1);
        will-change: transform;
        pointer-events: none;
      }
      .jv-arrow {
        width: 28px; height: 28px;
        filter: drop-shadow(0 0 8px var(--jv-color, #00F0FF))
                drop-shadow(0 2px 5px rgba(0,0,0,0.65));
        transform-origin: 3px 3px;
        transition: transform 120ms ease;
      }
      .jv-ptr.pressing .jv-arrow { transform: scale(0.84) rotate(-6deg); }

      .jv-pill {
        position: absolute; left: 22px; top: 18px;
        display: inline-flex; align-items: center; gap: 7px;
        padding: 5px 11px; border-radius: 999px;
        background: rgba(7, 13, 24, 0.90);
        border: 1.5px solid var(--jv-color, #00F0FF);
        color: #ECFEFF;
        font-size: 12px; font-weight: 600; letter-spacing: 0.2px;
        white-space: nowrap; max-width: 280px; overflow: hidden; text-overflow: ellipsis;
        box-shadow: 0 6px 22px rgba(0, 0, 0, 0.50),
                    0 0 14px color-mix(in srgb, var(--jv-color, #00F0FF) 42%, transparent);
        backdrop-filter: blur(8px);
      }
      .jv-dot {
        width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
        background: var(--jv-color, #00F0FF);
        box-shadow: 0 0 8px var(--jv-color, #00F0FF);
        animation: jvPulse 1.15s ease-in-out infinite;
      }
      .jv-tag { color: var(--jv-color, #00F0FF); font-weight: 800; font-size: 10.5px; letter-spacing: 0.8px; }

      /* Click ripple wave */
      .jv-ripple {
        position: fixed; left: 0; top: 0; width: 14px; height: 14px;
        margin-left: -7px; margin-top: -7px; border-radius: 50%;
        border: 2.5px solid var(--jv-color, #00F0FF);
        box-shadow: 0 0 14px var(--jv-color, #00F0FF);
        opacity: 0; pointer-events: none;
      }
      .jv-ripple.pop { animation: jvRipple 560ms cubic-bezier(0.16, 1, 0.3, 1) forwards; }

      @keyframes jvPulse {
        0%, 100% { transform: scale(1); opacity: 1; }
        50% { transform: scale(1.45); opacity: 0.55; }
      }
      @keyframes jvRipple {
        0% { transform: scale(0.4); opacity: 0.95; }
        100% { transform: scale(4.2); opacity: 0; }
      }
    </style>
    <div class="jv-layer" id="jvLayer">
      <div class="jv-box" id="jvBox"></div>
      <div class="jv-ripple" id="jvRipple"></div>
      <div class="jv-ptr" id="jvPtr">
        <svg class="jv-arrow" viewBox="0 0 28 28" fill="none" xmlns="http://www.w3.org/2000/svg">
          <path d="M4 3L23 12.2L14.3 15.1L11.2 24L4 3Z" fill="var(--jv-color, #00F0FF)" stroke="#FFFFFF" stroke-width="1.8" stroke-linejoin="round"/>
          <circle cx="5.5" cy="5.5" r="2.1" fill="#FFFFFF"/>
        </svg>
        <div class="jv-pill" id="jvPill">
          <span class="jv-dot"></span>
          <span class="jv-tag">JARVIS</span>
          <span class="jv-text" id="jvText">Looking here</span>
        </div>
      </div>
    </div>
  `;

  (document.documentElement || document.body).appendChild(host);

  const layer = shadow.getElementById('jvLayer');
  const box = shadow.getElementById('jvBox');
  const ptr = shadow.getElementById('jvPtr');
  const textEl = shadow.getElementById('jvText');
  const ripple = shadow.getElementById('jvRipple');
  let fadeTimer = null;

  const COLORS = {
    look: '#00F0FF',
    read: '#00F0FF',
    navigate: '#00E5FF',
    click: '#38BDF8',
    type: '#00FFA6',
    scroll: '#818CF8',
    done: '#22C55E',
  };

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  const api = {
    show(opts) {
      const o = opts || {};
      const mode = String(o.mode || 'look').toLowerCase();
      const color = COLORS[mode] || COLORS.look;
      layer.style.setProperty('--jv-color', color);
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 720;
      const x = clamp(Number.isFinite(o.x) ? o.x : vw * 0.5, 10, vw - 16);
      const y = clamp(Number.isFinite(o.y) ? o.y : vh * 0.35, 10, vh - 16);

      textEl.textContent = String(o.label || 'Looking here').slice(0, 48);
      ptr.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`;

      // Keep label pill inside right/bottom viewport edge
      const pill = shadow.getElementById('jvPill');
      if (x > vw - 260) {
        pill.style.left = 'auto';
        pill.style.right = '14px';
      } else {
        pill.style.left = '22px';
        pill.style.right = 'auto';
      }
      pill.style.top = (y > vh - 70) ? '-34px' : '18px';

      if (o.rect && o.rect.width > 2 && o.rect.height > 2) {
        const pad = 4;
        box.style.left = `${Math.round(o.rect.left - pad)}px`;
        box.style.top = `${Math.round(o.rect.top - pad)}px`;
        box.style.width = `${Math.round(o.rect.width + pad * 2)}px`;
        box.style.height = `${Math.round(o.rect.height + pad * 2)}px`;
        box.classList.add('show');
      } else {
        box.classList.remove('show');
      }

      layer.classList.add('visible');

      if (o.clickRipple) {
        ptr.classList.add('pressing');
        setTimeout(() => ptr.classList.remove('pressing'), 180);
        ripple.style.left = `${Math.round(x)}px`;
        ripple.style.top = `${Math.round(y)}px`;
        ripple.classList.remove('pop');
        void ripple.offsetWidth;
        ripple.classList.add('pop');
      }

      if (fadeTimer) clearTimeout(fadeTimer);
      const ttl = Number.isFinite(o.ttlMs) ? o.ttlMs : 9500;
      fadeTimer = setTimeout(() => {
        layer.classList.remove('visible');
        box.classList.remove('show');
      }, Math.max(1500, ttl));
      return { ok: true, x: Math.round(x), y: Math.round(y) };
    },
    pointElement(el, opts) {
      if (!el || typeof el.getBoundingClientRect !== 'function') {
        return api.show(opts);
      }
      try { el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'smooth' }); } catch (e) {}
      const r = el.getBoundingClientRect();
      const x = r.left + Math.min(r.width * 0.5, Math.max(18, r.width - 14));
      const y = r.top + r.height * 0.5;
      return api.show(Object.assign({}, opts || {}, {
        x, y,
        rect: { left: r.left, top: r.top, width: r.width, height: r.height }
      }));
    },
    hide() {
      layer.classList.remove('visible');
      box.classList.remove('show');
      return { ok: true };
    }
  };
  window.__jarvisVCursor = api;
  return api;
}
"""


def build_point_element_fn() -> str:
    """JS function `(el, arg) => ...` for `browse eval --ref <ref> --arg <json>`."""
    return (
        "(el, arg) => {\n"
        + _CURSOR_ENGINE_JS
        + "\n  const c = ensureJarvisCursor();\n"
        "  return c.pointElement(el, arg || {});\n"
        "}"
    )


def build_point_xy_fn() -> str:
    """JS function `(arg) => ...` (or standalone IIFE) for `browse eval --arg <json>`."""
    return (
        "(arg) => {\n"
        + _CURSOR_ENGINE_JS
        + "\n  const c = ensureJarvisCursor();\n"
        "  const o = arg || {};\n"
        "  if (o.selector) {\n"
        "    let el = null;\n"
        "    try { el = document.querySelector(o.selector); } catch (e) {}\n"
        "    if (el) return c.pointElement(el, o);\n"
        "  }\n"
        "  if (o.useActiveElement && document.activeElement && document.activeElement !== document.body) {\n"
        "    return c.pointElement(document.activeElement, o);\n"
        "  }\n"
        "  return c.show(o);\n"
        "}"
    )


def build_cdp_point_expr(
    *,
    x: float | None = None,
    y: float | None = None,
    selector: str = "",
    use_active_element: bool = False,
    label: str = "Looking here",
    mode: str = "look",
    click_ripple: bool = False,
    ttl_ms: int = 9500,
) -> str:
    """Self-contained expression for Vivaldi CDP Runtime.evaluate."""
    payload = {
        "label": label,
        "mode": mode,
        "clickRipple": bool(click_ripple),
        "ttlMs": int(ttl_ms),
    }
    if x is not None:
        payload["x"] = float(x)
    if y is not None:
        payload["y"] = float(y)
    if selector:
        payload["selector"] = selector
    if use_active_element:
        payload["useActiveElement"] = True
    return f"({build_point_xy_fn()})({json.dumps(payload, ensure_ascii=False)})"


def build_execute_prelude() -> str:
    """Async JS prelude prepended inside OpenCode Browse `execute` sandbox calls.

    Automatically:
    - Brings the active Vivaldi tab visibly to the foreground (`page.bringToFront()`).
    - Wraps `page.goto/click/fill/type/hover`, `page.locator(...)`, `ref(...)`, and
      `snapshot(...)` so Jarvis's holographic Virtual AI Cursor smoothly glides onto
      every element Jarvis inspects, clicks, or types into — purely visual, zero
      interference with the user's real mouse, and 100% fail-safe.
    """
    point_el_fn = build_point_element_fn()
    point_xy_fn = build_point_xy_fn()
    return f"""
const __jvPointEl = {point_el_fn};
const __jvPointXY = {point_xy_fn};
async function __jvFront() {{
  try {{ if (typeof page !== 'undefined' && page && page.bringToFront) await page.bringToFront(); }} catch (_e) {{}}
}}
async function __jvShow(opts) {{
  try {{
    if (typeof page !== 'undefined' && page && page.evaluate) {{
      await page.evaluate(__jvPointXY, opts || {{}});
    }}
  }} catch (_e) {{}}
}}
async function __jvHighlightLocator(loc, opts) {{
  try {{
    if (loc && typeof loc.evaluate === 'function') {{
      await loc.evaluate(__jvPointEl, opts || {{}});
      return;
    }}
  }} catch (_e) {{}}
  await __jvShow(opts);
}}
function __jvWrapLocator(loc, hint) {{
  if (!loc || typeof loc !== 'object' || loc.__jvWrapped) return loc;
  try {{ loc.__jvWrapped = true; }} catch (_e) {{}}
  for (const m of ['click', 'dblclick', 'fill', 'type', 'hover', 'press', 'check', 'selectOption']) {{
    if (typeof loc[m] !== 'function') continue;
    const orig = loc[m].bind(loc);
    loc[m] = async (...args) => {{
      await __jvFront();
      const mode = (m === 'fill' || m === 'type' || m === 'press') ? 'type' : (m === 'hover' ? 'look' : 'click');
      const preview = (m === 'fill' || m === 'type') && typeof args[0] === 'string' ? `: ${{args[0].slice(0, 22)}}` : '';
      const label = (m === 'fill' || m === 'type') ? `Typing${{preview}}` : (m === 'hover' ? 'Looking here' : `Clicking${{hint ? ' ' + hint : ''}}`);
      await __jvHighlightLocator(loc, {{ label, mode, clickRipple: mode === 'click' }});
      return await orig(...args);
    }};
  }}
  return loc;
}}
if (typeof page !== 'undefined' && page && !page.__jvPatched) {{
  try {{ page.__jvPatched = true; }} catch (_e) {{}}
  await __jvFront();
  if (typeof page.goto === 'function') {{
    const _origGoto = page.goto.bind(page);
    page.goto = async (url, ...rest) => {{
      const res = await _origGoto(url, ...rest);
      await __jvFront();
      let host = String(url || '').replace(/^https?:\\/\\//, '').split('/')[0].replace(/^www\\./, '').slice(0, 26);
      await __jvShow({{ label: host ? `Viewing ${{host}}` : 'Opening page', mode: 'navigate', clickRipple: true }});
      return res;
    }};
  }}
  for (const [m, mode, verb] of [
    ['click', 'click', 'Clicking'],
    ['fill', 'type', 'Typing'],
    ['type', 'type', 'Typing'],
    ['hover', 'look', 'Looking here'],
  ]) {{
    if (typeof page[m] !== 'function') continue;
    const _orig = page[m].bind(page);
    page[m] = async (sel, ...rest) => {{
      await __jvFront();
      const val = (mode === 'type' && typeof rest[0] === 'string') ? `: ${{rest[0].slice(0, 22)}}` : '';
      await __jvShow({{ selector: typeof sel === 'string' ? sel : '', label: `${{verb}}${{val}}`, mode, clickRipple: mode === 'click' }});
      return await _orig(sel, ...rest);
    }};
  }}
  if (typeof page.locator === 'function') {{
    const _origLoc = page.locator.bind(page);
    page.locator = (...args) => __jvWrapLocator(_origLoc(...args), typeof args[0] === 'string' ? args[0].slice(0, 18) : '');
  }}
}}
if (typeof ref === 'function') {{
  const _origRef = ref;
  ref = (r, ...rest) => __jvWrapLocator(_origRef(r, ...rest), String(r || '').slice(0, 12));
}}
if (typeof snapshot === 'function') {{
  const _origSnap = snapshot;
  snapshot = async (...args) => {{
    await __jvFront();
    await __jvShow({{ label: 'Reading page…', mode: 'read' }});
    return await _origSnap(...args);
  }};
}}
""".strip()

