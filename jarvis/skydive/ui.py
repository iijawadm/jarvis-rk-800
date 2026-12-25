"""HarmonyOS / HyperOS Fluid Glass GTK4/Libadwaita UI for Jarvis Skydive.

Reusable as BOTH:
- `SkydivePanel(embedded=True)` — native tab inside the main Jarvis RK 800 window
- `SkydiveWindow` — floating zero-VRAM pill overlay (`Float Skydive`)
"""
from __future__ import annotations

import math
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from . import agent

CSS = """
window.skydive-window,
window.skydive-window > box,
window.skydive-window.background {
    background-color: transparent;
    background-image: none;
    box-shadow: none;
    border: none;
    outline: none;
}

.skydive-canvas {
    background-color: transparent;
    padding: 18px;
}

.skydive-shell {
    background-color: rgba(13, 18, 28, 0.94);
    background-image: linear-gradient(
        155deg,
        rgba(38, 56, 86, 0.32) 0%,
        rgba(13, 18, 28, 0.96) 46%,
        rgba(9, 14, 24, 0.98) 100%
    );
    border: 1px solid rgba(148, 210, 255, 0.18);
    border-radius: 26px;
    padding: 14px 16px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.15),
                0 10px 24px rgba(0, 0, 0, 0.45);
    transition: border-color 220ms ease, box-shadow 220ms ease;
}

.skydive-shell.embedded {
    background-color: rgba(255, 255, 255, 0.048);
    background-image: linear-gradient(
        155deg,
        rgba(38, 56, 86, 0.28) 0%,
        rgba(255, 255, 255, 0.025) 48%,
        rgba(14, 165, 233, 0.025) 100%
    );
    border: 1px solid rgba(148, 210, 255, 0.16);
    border-radius: 20px;
    padding: 18px 20px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.14),
                0 10px 26px rgba(0, 0, 0, 0.26);
}

.skydive-shell.state-listening {
    border-color: rgba(251, 113, 133, 0.48);
}

.skydive-shell.state-thinking {
    border-color: rgba(251, 191, 36, 0.42);
}

.skydive-shell.state-acting {
    border-color: rgba(52, 211, 153, 0.42);
}

.skydive-shell.state-confirm {
    border-color: rgba(245, 158, 11, 0.55);
}

.skydive-title {
    font-size: 13.5px;
    font-weight: 700;
    letter-spacing: 0.01em;
    color: rgba(244, 248, 255, 0.95);
}

.skydive-shell.embedded .skydive-title {
    font-size: 18px;
}

.laya-pill {
    background-color: rgba(56, 189, 248, 0.11);
    border: 1px solid rgba(125, 211, 252, 0.24);
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 600;
    color: #bae6fd;
}

.laya-pill.fast {
    background-color: rgba(16, 185, 129, 0.14);
    border-color: rgba(52, 211, 153, 0.36);
    color: #a7f3d0;
}

.laya-pill.warn {
    background-color: rgba(245, 158, 11, 0.18);
    border-color: rgba(251, 191, 36, 0.45);
    color: #fde68a;
}

.skydive-hdr-btn {
    border-radius: 10px;
    min-width: 28px;
    min-height: 28px;
    padding: 2px 8px;
    font-size: 11.5px;
    font-weight: 600;
    background-color: rgba(255, 255, 255, 0.055);
    background-image: none;
    color: rgba(226, 236, 248, 0.88);
    border: 1px solid rgba(255, 255, 255, 0.09);
    box-shadow: none;
    transition: background-color 160ms ease, border-color 160ms ease;
}

.skydive-hdr-btn:hover {
    background-color: rgba(255, 255, 255, 0.11);
    border-color: rgba(148, 210, 255, 0.28);
}

.skydive-hdr-btn.mode-local {
    background-color: rgba(16, 185, 129, 0.16);
    border-color: rgba(52, 211, 153, 0.38);
    color: #a7f3d0;
}

.skydive-hdr-btn.close-btn:hover {
    background-color: rgba(239, 68, 68, 0.22);
    border-color: rgba(248, 113, 113, 0.40);
    color: #fecaca;
}

window.skydive-window entry.skydive-entry,
window.jarvis-window entry.skydive-entry,
entry.skydive-entry {
    background-color: rgba(255, 255, 255, 0.055);
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 16px;
    color: #f4f7fb;
    padding: 8px 16px;
    min-height: 46px;
    font-size: 14px;
    outline: none;
    box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.20);
    transition: border-color 180ms ease, background-color 180ms ease;
}

window.skydive-window entry.skydive-entry:focus-within,
window.skydive-window entry.skydive-entry:focus,
window.jarvis-window entry.skydive-entry:focus-within,
window.jarvis-window entry.skydive-entry:focus,
entry.skydive-entry:focus-within {
    background-color: rgba(255, 255, 255, 0.085);
    border-color: rgba(148, 210, 255, 0.34);
    outline: none;
    outline-width: 0px;
    box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.18);
}

window.skydive-window entry.skydive-entry text,
window.jarvis-window entry.skydive-entry text {
    outline: none;
    outline-width: 0px;
}

.skydive-action-btn {
    border-radius: 15px;
    min-width: 46px;
    min-height: 46px;
    padding: 0 12px;
    font-size: 13px;
    font-weight: 700;
    background-color: rgba(255, 255, 255, 0.065);
    background-image: none;
    color: rgba(235, 243, 252, 0.92);
    border: 1px solid rgba(255, 255, 255, 0.10);
    box-shadow: none;
    outline: none;
    transition: background-color 160ms ease, border-color 160ms ease;
}

.skydive-action-btn:hover {
    background-color: rgba(255, 255, 255, 0.13);
    border-color: rgba(148, 210, 255, 0.30);
}

.skydive-action-btn.send-btn {
    background-color: rgba(56, 189, 248, 0.20);
    border-color: rgba(125, 211, 252, 0.38);
    color: #e0f2fe;
}

.skydive-action-btn.send-btn:hover {
    background-color: rgba(56, 189, 248, 0.30);
}

.skydive-action-btn.stop-btn {
    background-color: rgba(239, 68, 68, 0.22);
    border-color: rgba(248, 113, 113, 0.46);
    color: #fecaca;
}

.skydive-action-btn.mic-active {
    background-color: rgba(225, 29, 72, 0.85);
    border-color: #fb7185;
    color: #ffffff;
}

.skydive-chip-btn {
    border-radius: 999px;
    padding: 4px 11px;
    min-height: 28px;
    font-size: 11.5px;
    font-weight: 500;
    background-color: rgba(255, 255, 255, 0.045);
    background-image: none;
    color: rgba(214, 228, 246, 0.86);
    border: 1px solid rgba(255, 255, 255, 0.09);
    box-shadow: none;
    transition: background-color 150ms ease, border-color 150ms ease, color 150ms ease;
}

.skydive-chip-btn:hover {
    background-color: rgba(125, 211, 252, 0.14);
    border-color: rgba(125, 211, 252, 0.30);
    color: #f0f9ff;
}

.skydive-drawer {
    margin-top: 8px;
    padding: 10px 12px;
    background-color: rgba(255, 255, 255, 0.042);
    border-radius: 16px;
    border: 1px solid rgba(255, 255, 255, 0.08);
}

.skydive-drawer-status {
    color: #7dd3fc;
    font-size: 12px;
    font-weight: 600;
}

.skydive-drawer-meta {
    font-family: monospace;
    font-size: 11px;
    color: rgba(186, 206, 232, 0.68);
}

.skydive-drawer-reply {
    color: #f1f5f9;
    font-size: 13.5px;
}

.skydive-drawer-steps {
    font-family: monospace;
    font-size: 11px;
    color: rgba(196, 214, 236, 0.64);
}

.skydive-confirm-card {
    background-color: rgba(245, 158, 11, 0.12);
    border: 1px solid rgba(251, 191, 36, 0.42);
    border-radius: 12px;
    padding: 8px 10px;
}

.skydive-confirm-ok {
    background-color: rgba(16, 185, 129, 0.24);
    border: 1px solid rgba(52, 211, 153, 0.50);
    color: #d1fae5;
    border-radius: 10px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: 600;
}

.skydive-confirm-cancel {
    background-color: rgba(239, 68, 68, 0.18);
    border: 1px solid rgba(248, 113, 113, 0.36);
    color: #fecaca;
    border-radius: 10px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: 600;
}

.skydive-mini-btn {
    border-radius: 8px;
    padding: 2px 8px;
    min-height: 24px;
    font-size: 11px;
    background-color: rgba(255, 255, 255, 0.055);
    background-image: none;
    color: rgba(214, 228, 246, 0.80);
    border: 1px solid rgba(255, 255, 255, 0.08);
    box-shadow: none;
}

.skydive-mini-btn:hover {
    background-color: rgba(255, 255, 255, 0.12);
}

.skydive-footer-dim {
    font-size: 10.5px;
    color: rgba(168, 188, 216, 0.52);
    letter-spacing: 0.02em;
}

.skydive-history-card {
    background-color: rgba(255, 255, 255, 0.042);
    border: 1px solid rgba(255, 255, 255, 0.09);
    border-radius: 18px;
    padding: 16px 18px;
}

.skydive-history-item {
    background-color: rgba(255, 255, 255, 0.035);
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 12px;
    padding: 10px 12px;
}

.skydive-history-prompt {
    font-size: 13px;
    font-weight: 600;
    color: rgba(240, 246, 255, 0.94);
}

.skydive-history-reply {
    font-size: 12px;
    color: rgba(202, 218, 238, 0.80);
}
"""

_ORB_COLORS = {
    "idle": (0.22, 0.74, 0.97),       # #38bdf8 sky cyan
    "listening": (0.98, 0.44, 0.52),  # #fb7185 coral
    "thinking": (0.98, 0.75, 0.14),   # #fbbf24 amber
    "acting": (0.20, 0.83, 0.60),     # #34d399 emerald
    "confirm": (0.96, 0.62, 0.04),    # #f59e0b warning
}

_skydive_css_loaded = False


def load_skydive_css() -> None:
    """Install Skydive Fluid Glass CSS once per process."""
    global _skydive_css_loaded
    if _skydive_css_loaded:
        return
    disp = Gdk.Display.get_default()
    if disp is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(CSS)
    Gtk.StyleContext.add_provider_for_display(
        disp, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
    )
    _skydive_css_loaded = True


class LivingOrb(Gtk.DrawingArea):
    """Minimal 26x26 Cairo luminous glass orb with restrained HarmonyOS pulse."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(26)
        self.set_content_height(26)
        self.set_valign(Gtk.Align.CENTER)
        self._state = "idle"
        self._phase = 0.0
        self._timer_id = 0
        self.set_draw_func(self._draw)
        self.connect("destroy", self._on_destroy)
        self._schedule_tick()

    def set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state if state in _ORB_COLORS else "idle"
        self._schedule_tick()
        self.queue_draw()

    def _schedule_tick(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        interval = 90 if self._state == "idle" else 34
        self._timer_id = GLib.timeout_add(interval, self._tick)

    def _tick(self) -> bool:
        step = 0.08 if self._state == "idle" else 0.16
        self._phase = (self._phase + step) % (math.pi * 2)
        self.queue_draw()
        return True

    def _on_destroy(self, _w) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

    def _draw(self, _area, ctx, width: int, height: int) -> None:
        cx, cy = width / 2.0, height / 2.0
        r, g, b = _ORB_COLORS[self._state]
        pulse = 0.5 + 0.5 * math.sin(self._phase)

        ctx.arc(cx, cy, 10.5 + pulse * (2.2 if self._state != "idle" else 1.0), 0, math.pi * 2)
        ctx.set_source_rgba(r, g, b, 0.12 + 0.08 * pulse)
        ctx.fill()

        if self._state in ("thinking", "listening"):
            ctx.set_line_width(1.8)
            ctx.set_source_rgba(r, g, b, 0.78)
            start = self._phase * (1.8 if self._state == "thinking" else 0.8)
            ctx.arc(cx, cy, 10.2, start, start + math.pi * 0.75)
            ctx.stroke()

        ctx.arc(cx, cy, 7.2, 0, math.pi * 2)
        ctx.set_source_rgba(r * 0.82, g * 0.86, b * 0.96, 0.92)
        ctx.fill()

        ctx.arc(cx - 1.3, cy - 1.4, 3.6, 0, math.pi * 2)
        ctx.set_source_rgba(min(1.0, r + 0.42), min(1.0, g + 0.42), min(1.0, b + 0.42), 0.52)
        ctx.fill()

        ctx.arc(cx - 2.3, cy - 2.4, 1.5, 0, math.pi * 2)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.78)
        ctx.fill()


class SkydivePanel(Gtk.Box):
    """Reusable Skydive command panel (embedded tab OR floating pill)."""

    def __init__(
        self,
        *,
        embedded: bool = False,
        on_popout: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14 if embedded else 0)
        self._embedded = embedded
        self._on_popout = on_popout
        self._on_close = on_close

        self._mode = "cloud"
        self._speak = True
        self._busy = False
        self._recording = False
        self._rec_proc: subprocess.Popen | None = None
        self._rec_path: str | None = None
        self._cancel = threading.Event()
        self._pending_confirm_goal: str | None = None
        self._last_reply = ""
        self._history: list[dict] = []

        if embedded:
            self.set_hexpand(True)
            self.set_vexpand(True)

        self.shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10 if not embedded else 14)
        self.shell.add_css_class("skydive-shell")
        if embedded:
            self.shell.add_css_class("embedded")
            self.shell.set_hexpand(True)
        else:
            self.shell.set_size_request(628, -1)
        self.append(self.shell)

        # ---- Zone A: Header (draggable via Gtk.WindowHandle in floating mode) ----
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hdr.set_valign(Gtk.Align.CENTER)
        self.shell.append(hdr)

        h_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        h_box.set_valign(Gtk.Align.CENTER)
        h_box.set_hexpand(True)

        self.orb = LivingOrb()
        h_box.append(self.orb)

        title = Gtk.Label(label="Skydive" if embedded else "Jarvis Skydive")
        title.add_css_class("skydive-title")
        h_box.append(title)

        self.laya_pill = Gtk.Label(label="Laya · Ready")
        self.laya_pill.add_css_class("laya-pill")
        self.laya_pill.set_tooltip_text("Laya System-1 Fast-Path & Safety Gate")
        h_box.append(self.laya_pill)

        if embedded:
            hdr.append(h_box)
        else:
            handle = Gtk.WindowHandle()
            handle.set_hexpand(True)
            handle.set_child(h_box)
            hdr.append(handle)

        self.mode_btn = Gtk.Button()
        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.mode_ico = Gtk.Image.new_from_icon_name("weather-few-clouds-symbolic")
        self.mode_ico.set_pixel_size(14)
        mode_box.append(self.mode_ico)
        self.mode_lbl = Gtk.Label(label="Cloud")
        mode_box.append(self.mode_lbl)
        self.mode_btn.set_child(mode_box)
        self.mode_btn.add_css_class("skydive-hdr-btn")
        self.mode_btn.set_tooltip_text("تبديل الدماغ: Cloud (0 VRAM) ↔ Omni 3B (صوت عربي + رؤية) ↔ Qwen3-VL 2B (Ctrl+M)")
        self.mode_btn.connect("clicked", self._on_mode_toggle)
        hdr.append(self.mode_btn)

        self.tts_btn = Gtk.Button.new_from_icon_name("audio-volume-high-symbolic")
        self.tts_btn.add_css_class("skydive-hdr-btn")
        self.tts_btn.set_tooltip_text("تشغيل / كتم الصوت (Google Gemini TTS)")
        self.tts_btn.connect("clicked", self._on_tts_toggle)
        hdr.append(self.tts_btn)

        if embedded and on_popout is not None:
            pop_btn = Gtk.Button()
            pop_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            pop_ico = Gtk.Image.new_from_icon_name("view-fullscreen-symbolic")
            pop_ico.set_pixel_size(13)
            pop_box.append(pop_ico)
            pop_box.append(Gtk.Label(label="Float Pill"))
            pop_btn.set_child(pop_box)
            pop_btn.add_css_class("skydive-hdr-btn")
            pop_btn.set_tooltip_text("فتح كنافذة عائمة فوق الشاشة")
            pop_btn.connect("clicked", lambda _b: on_popout())
            hdr.append(pop_btn)

        self.drawer_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
        self.drawer_btn.add_css_class("skydive-hdr-btn")
        self.drawer_btn.set_tooltip_text("إظهار / إخفاء التفاصيل")
        self.drawer_btn.connect("clicked", self._on_toggle_drawer)
        hdr.append(self.drawer_btn)

        if not embedded and on_close is not None:
            close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
            close_btn.add_css_class("skydive-hdr-btn")
            close_btn.add_css_class("close-btn")
            close_btn.set_tooltip_text("إغلاق")
            close_btn.connect("clicked", lambda _b: on_close())
            hdr.append(close_btn)

        # Subtitle in embedded tab mode
        if embedded:
            sub = Gtk.Label(
                label="تحكم فائق السرعة بسطح المكتب عبر Laya System-1 + Tine Wayland + AT-SPI + رؤية سحابية أو محلية (0 MiB VRAM).",
                xalign=0,
                wrap=True,
            )
            sub.add_css_class("dim-label")
            self.shell.append(sub)

        # ---- Zone B: Hero Command Capsule Row ----
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_valign(Gtk.Align.CENTER)
        self.shell.append(bar)

        self.entry = Gtk.Entry()
        self.entry.add_css_class("skydive-entry")
        self.entry.set_hexpand(True)
        self.entry.set_placeholder_text("اطلب من جارفيس أي شيء… أو اضغط المايك (عربي / EN)")
        self.entry.connect("activate", self._on_submit)
        bar.append(self.entry)

        self.mic_btn = Gtk.Button.new_from_icon_name("audio-input-microphone-symbolic")
        self.mic_btn.add_css_class("skydive-action-btn")
        self.mic_btn.set_tooltip_text("تحدّث الآن — Groq Whisper AR+EN (Ctrl+Space)")
        self.mic_btn.connect("clicked", self._on_mic_toggle)
        bar.append(self.mic_btn)

        self.primary_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        self.primary_btn.add_css_class("skydive-action-btn")
        self.primary_btn.add_css_class("send-btn")
        self.primary_btn.set_tooltip_text("تنفيذ (Enter) / إيقاف فوري (Esc)")
        self.primary_btn.connect("clicked", self._on_primary_clicked)
        bar.append(self.primary_btn)

        # ---- Zone C: Compact Quick-Action Starter Chips ----
        chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        chips.set_halign(Gtk.Align.START if embedded else Gtk.Align.CENTER)
        self.shell.append(chips)

        for icon_name, lbl, action in [
            ("system-search-symbolic", "بحث سريع", self._prefill_search),
            ("globe-symbolic", "افتح فيفالدي", lambda: self._start_task("افتح فيفالدي")),
            ("applications-graphics-symbolic", "ارسم نجمة", lambda: self._start_task("ارسم نجمة")),
            ("view-reveal-symbolic", "شو عالشاشة؟", lambda: self._start_task("شو شايف على الشاشة حالياً؟")),
        ]:
            btn = Gtk.Button()
            b_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            ico = Gtk.Image.new_from_icon_name(icon_name)
            ico.set_pixel_size(13)
            b_box.append(ico)
            b_box.append(Gtk.Label(label=lbl))
            btn.set_child(b_box)
            btn.add_css_class("skydive-chip-btn")
            btn.connect("clicked", lambda _b, fn=action: fn())
            chips.append(btn)

        # ---- Zone D: Animated Drawer ----
        self.revealer = Gtk.Revealer()
        self.revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.revealer.set_transition_duration(220)
        self.revealer.set_reveal_child(False)
        self.shell.append(self.revealer)

        drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        drawer.add_css_class("skydive-drawer")
        self.revealer.set_child(drawer)

        d_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.status_lbl = Gtk.Label(xalign=0)
        self.status_lbl.add_css_class("skydive-drawer-status")
        self.status_lbl.set_hexpand(True)
        self.status_lbl.set_wrap(True)
        d_hdr.append(self.status_lbl)

        self.meta_lbl = Gtk.Label(label="")
        self.meta_lbl.add_css_class("skydive-drawer-meta")
        d_hdr.append(self.meta_lbl)

        copy_btn = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_btn.set_tooltip_text("نسخ الرد")
        copy_btn.add_css_class("skydive-mini-btn")
        copy_btn.connect("clicked", self._on_copy)
        d_hdr.append(copy_btn)

        hide_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
        hide_btn.set_tooltip_text("إخفاء")
        hide_btn.add_css_class("skydive-mini-btn")
        hide_btn.connect("clicked", lambda _b: self._set_drawer(False))
        d_hdr.append(hide_btn)
        drawer.append(d_hdr)

        self.confirm_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.confirm_box.add_css_class("skydive-confirm-card")
        self.confirm_box.set_visible(False)
        self.confirm_lbl = Gtk.Label(xalign=0)
        self.confirm_lbl.add_css_class("skydive-drawer-reply")
        self.confirm_lbl.set_hexpand(True)
        self.confirm_lbl.set_wrap(True)
        self.confirm_box.append(self.confirm_lbl)

        ok_btn = Gtk.Button(label="✓ تأكيد")
        ok_btn.add_css_class("skydive-confirm-ok")
        ok_btn.connect("clicked", self._on_confirm_yes)
        self.confirm_box.append(ok_btn)

        no_btn = Gtk.Button(label="✕ إلغاء")
        no_btn.add_css_class("skydive-confirm-cancel")
        no_btn.connect("clicked", self._on_confirm_no)
        self.confirm_box.append(no_btn)
        drawer.append(self.confirm_box)

        self.reply_lbl = Gtk.Label(xalign=0)
        self.reply_lbl.add_css_class("skydive-drawer-reply")
        self.reply_lbl.set_wrap(True)
        self.reply_lbl.set_selectable(True)
        drawer.append(self.reply_lbl)

        self.steps_lbl = Gtk.Label(xalign=0)
        self.steps_lbl.add_css_class("skydive-drawer-steps")
        self.steps_lbl.set_wrap(True)
        self.steps_lbl.set_visible(False)
        drawer.append(self.steps_lbl)

        footer = Gtk.Label(label="Laya System-1  ·  Tine Wayland  ·  AT-SPI  ·  0 MiB VRAM")
        footer.add_css_class("skydive-footer-dim")
        footer.set_halign(Gtk.Align.START)
        drawer.append(footer)

        # ---- Zone E: Recent Activity Card (Embedded tab inside Jarvis RK 800) ----
        self._history_box: Gtk.Box | None = None
        self._history_empty: Gtk.Label | None = None
        if embedded:
            h_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            h_card.add_css_class("skydive-history-card")
            h_card.set_hexpand(True)

            hc_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            eyebrow = Gtk.Label(label="RECENT SKYDIVE ACTIVITY", xalign=0)
            eyebrow.add_css_class("section-eyebrow")
            eyebrow.set_hexpand(True)
            hc_hdr.append(eyebrow)

            clr_btn = Gtk.Button(label="Clear")
            clr_btn.add_css_class("skydive-mini-btn")
            clr_btn.connect("clicked", lambda _b: self._clear_history())
            hc_hdr.append(clr_btn)
            h_card.append(hc_hdr)

            self._history_empty = Gtk.Label(
                label="No commands run yet — try a quick chip above or speak with the mic.",
                xalign=0,
                wrap=True,
            )
            self._history_empty.add_css_class("dim-label")
            h_card.append(self._history_empty)

            self._history_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            h_card.append(self._history_box)
            self.append(h_card)

    def handle_key(self, keyval: int, state: Gdk.ModifierType) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if keyval == Gdk.KEY_Escape:
            if self._busy or self._recording:
                self._on_stop()
            elif self.revealer.get_reveal_child():
                self._set_drawer(False)
            return True
        if ctrl and keyval == Gdk.KEY_space:
            self._on_mic_toggle(None)
            return True
        if ctrl and keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self._on_mode_toggle(None)
            return True
        if ctrl and keyval in (Gdk.KEY_l, Gdk.KEY_L):
            self.entry.set_text("")
            self.entry.grab_focus()
            return True
        return False

    def shutdown(self) -> None:
        self._cancel.set()
        agent.stop_speaking()
        if self._rec_proc and self._rec_proc.poll() is None:
            try:
                self._rec_proc.terminate()
            except Exception:
                pass
        self._recording = False

    def focus_entry(self) -> None:
        self.entry.grab_focus()

    def _set_state(self, state: str) -> None:
        self.orb.set_state(state)
        for cls in ("state-listening", "state-thinking", "state-acting", "state-confirm"):
            self.shell.remove_css_class(cls)
        if state in ("listening", "thinking", "acting", "confirm"):
            self.shell.add_css_class(f"state-{state}")

    def _set_laya_badge(self, text: str, kind: str = "normal") -> None:
        self.laya_pill.set_text(text)
        self.laya_pill.remove_css_class("fast")
        self.laya_pill.remove_css_class("warn")
        if kind in ("fast", "warn"):
            self.laya_pill.add_css_class(kind)

    def _set_drawer(self, visible: bool) -> None:
        self.revealer.set_reveal_child(visible)
        self.drawer_btn.set_icon_name("go-up-symbolic" if visible else "go-down-symbolic")

    def _on_toggle_drawer(self, _btn) -> None:
        self._set_drawer(not self.revealer.get_reveal_child())

    def _show(self, status: str, reply: str | None = None, *, meta: str = "", steps: list[str] | None = None) -> None:
        self._set_drawer(True)
        self.status_lbl.set_text(status)
        if meta is not None:
            self.meta_lbl.set_text(meta)
        if reply is not None:
            self._last_reply = reply
            self.reply_lbl.set_text(reply)
            self.reply_lbl.set_visible(bool(reply))
        if steps is not None:
            if steps:
                lines = [f"{i}. {s}" for i, s in enumerate(steps, 1)]
                self.steps_lbl.set_text("\n".join(lines))
                self.steps_lbl.set_visible(True)
            else:
                self.steps_lbl.set_visible(False)

    def _append_history(self, goal: str, res: dict) -> None:
        if self._history_box is None:
            return
        dec = res.get("decision") or {}
        route = str(dec.get("route") or "chat")
        ms = float(res.get("elapsed_ms") or 0.0)
        fast = bool(res.get("fast_path"))
        reply = str(res.get("reply") or "")
        badge = f"⚡ {route} · {ms:.0f} ms" if fast else f"{route} · {ms:.0f} ms"

        self._history.insert(0, {"goal": goal, "badge": badge, "reply": reply, "ok": bool(res.get("ok"))})
        self._history = self._history[:10]
        self._rebuild_history()

    def _clear_history(self) -> None:
        self._history.clear()
        self._rebuild_history()

    def _rebuild_history(self) -> None:
        if self._history_box is None:
            return
        child = self._history_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._history_box.remove(child)
            child = nxt
        if self._history_empty is not None:
            self._history_empty.set_visible(len(self._history) == 0)
        for item in self._history:
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            row.add_css_class("skydive-history-item")
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            g_lbl = Gtk.Label(label=item["goal"], xalign=0, wrap=True)
            g_lbl.add_css_class("skydive-history-prompt")
            g_lbl.set_hexpand(True)
            top.append(g_lbl)
            b_lbl = Gtk.Label(label=item["badge"])
            b_lbl.add_css_class("laya-pill")
            if item["badge"].startswith("⚡"):
                b_lbl.add_css_class("fast")
            elif not item["ok"]:
                b_lbl.add_css_class("warn")
            top.append(b_lbl)
            row.append(top)
            if item["reply"]:
                r_lbl = Gtk.Label(label=item["reply"][:260], xalign=0, wrap=True, selectable=True)
                r_lbl.add_css_class("skydive-history-reply")
                row.append(r_lbl)
            self._history_box.append(row)

    def _set_primary_mode(self, busy: bool) -> None:
        if busy:
            self.primary_btn.set_icon_name("media-playback-stop-symbolic")
            self.primary_btn.remove_css_class("send-btn")
            self.primary_btn.add_css_class("stop-btn")
        else:
            self.primary_btn.set_icon_name("go-next-symbolic")
            self.primary_btn.remove_css_class("stop-btn")
            self.primary_btn.add_css_class("send-btn")

    def _prefill_search(self) -> None:
        txt = "افتح فيفالدي وابحث عن "
        self.entry.set_text(txt)
        self.entry.grab_focus()
        self.entry.set_position(len(txt))

    def _on_copy(self, _btn) -> None:
        if not self._last_reply:
            return
        disp = Gdk.Display.get_default()
        if disp:
            disp.get_clipboard().set(self._last_reply)
            self.meta_lbl.set_text("copied")

    def _on_mode_toggle(self, _btn) -> None:
        if self._mode == "cloud":
            self._mode = "omni"
            self.mode_ico.set_from_icon_name("audio-headset-symbolic")
            self.mode_lbl.set_text("Omni 3B")
            self.mode_btn.add_css_class("mode-local")
            self._show(
                "الدماغ المحلي: Qwen2.5-Omni-3B (صوت عربي + رؤية)",
                "يسمع صوتك العربي مباشرة + يرى الشاشة على GTX 1660 Ti (تشغيل عند الطلب مع مقاطعة فورية).",
                meta="Omni 3B",
                steps=[],
            )
        elif self._mode == "omni":
            self._mode = "local"
            self.mode_ico.set_from_icon_name("computer-symbolic")
            self.mode_lbl.set_text("2B-VL")
            self.mode_btn.add_css_class("mode-local")
            self._show("المحرك البصري: Qwen3-VL 2B محلي", "يتفرّغ تلقائياً من الـ VRAM بعد التنفيذ.", meta="local", steps=[])
        else:
            self._mode = "cloud"
            self.mode_ico.set_from_icon_name("weather-few-clouds-symbolic")
            self.mode_lbl.set_text("Cloud")
            self.mode_btn.remove_css_class("mode-local")
            self._show("المحرك البصري: Gemini 3.1 Flash Lite", "استهلاك VRAM ثابت: 0 MiB.", meta="0 VRAM", steps=[])

    def _on_tts_toggle(self, _btn) -> None:
        self._speak = not self._speak
        if not self._speak:
            agent.stop_speaking()
        self.tts_btn.set_icon_name("audio-volume-high-symbolic" if self._speak else "audio-volume-muted-symbolic")

    def _on_primary_clicked(self, _btn) -> None:
        if self._busy or self._recording:
            self._on_stop()
        else:
            self._on_submit(self.entry)

    def _on_stop(self) -> None:
        self._cancel.set()
        agent.stop_speaking()
        if self._rec_proc and self._rec_proc.poll() is None:
            self._rec_proc.terminate()
            self._recording = False
            self.mic_btn.remove_css_class("mic-active")
            self.mic_btn.set_icon_name("audio-input-microphone-symbolic")
        self._busy = False
        self._set_primary_mode(False)
        self._set_state("idle")
        self._set_laya_badge("Laya · Ready")
        self.confirm_box.set_visible(False)
        self._show("تم الإيقاف.", "", meta="", steps=[])

    def _on_confirm_yes(self, _btn) -> None:
        goal = self._pending_confirm_goal
        self._pending_confirm_goal = None
        self.confirm_box.set_visible(False)
        if goal:
            self._start_task(goal, allow_confirm=True)

    def _on_confirm_no(self, _btn) -> None:
        self._pending_confirm_goal = None
        self.confirm_box.set_visible(False)
        self._set_state("idle")
        self._set_laya_badge("Laya · Ready")
        self._show("تم إلغاء الطلب حفاظاً على الأمان.", "", meta="cancelled", steps=[])

    def _on_submit(self, _entry) -> None:
        goal = self.entry.get_text().strip()
        if not goal or self._busy:
            return
        self.entry.set_text("")
        self._start_task(goal)

    def _on_mic_toggle(self, _btn) -> None:
        agent.stop_speaking()  # Instant barge-in interrupt
        if self._busy:
            return
        if not self._recording:
            tf = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            self._rec_path = tf.name
            tf.close()
            try:
                self._rec_proc = subprocess.Popen(
                    ["arecord", "-D", "default", "-f", "S16_LE", "-r", "16000", "-c", "1", self._rec_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                self._show("تعذّر فتح المايك.", str(exc), meta="err", steps=[])
                return
            self._recording = True
            self.mic_btn.add_css_class("mic-active")
            self.mic_btn.set_icon_name("media-record-symbolic")
            self._set_state("listening")
            if self._mode == "omni":
                self._set_laya_badge("Omni 3B · Listening")
                self._show("يستمع مباشرةً إلى Qwen2.5-Omni-3B… اضغط المايك للإرسال (Ctrl+Space)", "", meta="16kHz", steps=[])
            else:
                self._set_laya_badge("Whisper · Listening")
                self._show("يستمع الآن… اضغط المايك مجدداً للإرسال (Ctrl+Space)", "", meta="16kHz", steps=[])
        else:
            self._recording = False
            self.mic_btn.remove_css_class("mic-active")
            self.mic_btn.set_icon_name("audio-input-microphone-symbolic")
            if self._rec_proc and self._rec_proc.poll() is None:
                self._rec_proc.terminate()
                try:
                    self._rec_proc.wait(timeout=2)
                except Exception:
                    self._rec_proc.kill()
            rec_file = self._rec_path
            self._rec_path = None
            if not rec_file or not Path(rec_file).is_file():
                self._set_state("idle")
                self._set_laya_badge("Laya · Ready")
                self._show("لم يُلتقط صوت.", "", meta="", steps=[])
                return

            if self._mode == "omni":
                self._busy = True
                self._cancel.clear()
                self._set_primary_mode(True)
                self._set_state("thinking")
                self._set_laya_badge("Omni 3B · Audio")
                self._show("يُعالج الصوت محلياً عبر Qwen2.5-Omni-3B…", "", meta="", steps=[])
                speak = self._speak

                def _omni_worker() -> None:
                    try:
                        raw = Path(rec_file).read_bytes()
                    finally:
                        Path(rec_file).unlink(missing_ok=True)
                    res = agent.run_omni_audio(
                        raw,
                        on_status=lambda s: GLib.idle_add(self._show, s),
                        cancel_event=self._cancel,
                    )
                    GLib.idle_add(self._finish_task, "🎙 صوت مباشر (Omni 3B)", res)
                    reply = str(res.get("reply") or "")
                    if speak and reply and res.get("ok"):
                        agent.speak_text(reply)

                threading.Thread(target=_omni_worker, daemon=True).start()
                return

            self._set_state("thinking")
            self._set_laya_badge("Whisper · STT")
            self._show("جاري تحويل الصوت (Groq Whisper AR+EN)…", "", meta="", steps=[])

            def _stt_worker() -> None:
                try:
                    raw = Path(rec_file).read_bytes()
                    text = agent.transcribe_wav_bytes(raw)
                finally:
                    Path(rec_file).unlink(missing_ok=True)
                if text:
                    GLib.idle_add(self._start_task, text)
                else:
                    GLib.idle_add(self._set_state, "idle")
                    GLib.idle_add(self._set_laya_badge, "Laya · Ready")
                    GLib.idle_add(self._show, "لم يُسمع كلام واضح — جرّب مجدداً.", "", meta="", steps=[])

            threading.Thread(target=_stt_worker, daemon=True).start()

    def _start_task(self, goal: str, *, allow_confirm: bool = False) -> None:
        if self._busy:
            return
        self._busy = True
        self._cancel.clear()
        self.confirm_box.set_visible(False)
        self._set_primary_mode(True)
        self._set_state("thinking")
        self._set_laya_badge("Laya · Routing")
        self._show(f"▶ {goal}", "", meta="", steps=[])
        mode = self._mode
        speak = self._speak

        def _on_status(msg: str) -> None:
            if "Fast-Path" in msg or "drawing" in msg or ("Step " in msg and ":" in msg):
                GLib.idle_add(self._set_state, "acting")
            GLib.idle_add(self._show, msg)

        def _worker() -> None:
            res = agent.run_task(
                goal,
                mode=mode,
                allow_confirm=allow_confirm,
                on_status=_on_status,
                cancel_event=self._cancel,
            )
            GLib.idle_add(self._finish_task, goal, res)
            reply = str(res.get("reply") or "")
            if speak and reply and res.get("ok"):
                agent.speak_text(reply)

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_task(self, goal: str, res: dict) -> None:
        self._busy = False
        self._set_primary_mode(False)
        reply = str(res.get("reply") or "")
        steps = list(res.get("steps") or [])
        ms = float(res.get("elapsed_ms") or 0.0)
        dec = res.get("decision") or {}
        route = str(dec.get("route") or "chat")
        fast = bool(res.get("fast_path"))

        self._append_history(goal, res)

        if res.get("needs_confirm"):
            self._pending_confirm_goal = goal
            risk_pct = int(float(dec.get("risk_prob", 0.9)) * 100)
            self._set_state("confirm")
            self._set_laya_badge(f"⚠ Risk {risk_pct}%", "warn")
            self.confirm_lbl.set_text(reply)
            self.confirm_box.set_visible(True)
            self._show("بانتظار تأكيد الأمان من Laya", "", meta=f"{ms:.0f} ms", steps=steps)
            return

        if res.get("cancelled"):
            self._set_state("idle")
            self._set_laya_badge("Laya · Ready")
            self._show("تم الإيقاف.", reply, meta=f"{ms:.0f} ms", steps=steps)
            return

        if res.get("ok"):
            self._set_state("idle")
            if fast:
                self._set_laya_badge(f"⚡ Laya · {ms:.0f} ms", "fast")
                hdr = "⚡ تم عبر مسار Laya السريع"
            else:
                self._set_laya_badge(f"Laya · {route} · {dec.get('latency_ms', 0)} ms")
                hdr = f"✓ تم ({len(steps)} خطوة)"
            self._show(hdr, reply, meta=f"{ms:.0f} ms", steps=steps)
        else:
            self._set_state("idle")
            self._set_laya_badge("Laya · Error", "warn")
            self._show("تعذّر إكمال الطلب", reply, meta=f"{ms:.0f} ms", steps=steps)


class SkydiveWindow(Adw.ApplicationWindow):
    """Floating frosted-glass pill window wrapping `SkydivePanel`."""

    def __init__(self, app: Adw.Application, *, on_closed: Callable[[], None] | None = None) -> None:
        super().__init__(application=app, title="Jarvis Skydive")
        self._on_closed = on_closed
        self.set_default_size(-1, -1)
        self.set_resizable(False)
        self.set_decorated(False)
        self.add_css_class("skydive-window")

        canvas = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        canvas.add_css_class("skydive-canvas")
        self.set_content(canvas)

        self.panel = SkydivePanel(embedded=False, on_close=self.close)
        canvas.append(self.panel)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", lambda _c, kv, _kc, st: self.panel.handle_key(kv, st))
        self.add_controller(key_ctrl)

        self.connect("close-request", self._handle_close)
        self.panel.focus_entry()

    def _handle_close(self, _win) -> bool:
        self.panel.shutdown()
        if self._on_closed is not None:
            try:
                self._on_closed()
            except Exception:
                pass
        return False


def _setup_icon_theme() -> None:
    disp = Gdk.Display.get_default()
    if not disp:
        return
    theme = Gtk.IconTheme.get_for_display(disp)
    base = Path(__file__).resolve().parents[2]
    for candidate in (base / "assets" / "icon", base / "icons"):
        if candidate.is_dir():
            theme.add_search_path(str(candidate))
    Gtk.Window.set_default_icon_name("com.jarvis.skydive")


class SkydiveApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id="com.jarvis.skydive")

    def do_activate(self) -> None:
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        _setup_icon_theme()
        load_skydive_css()
        win = self.props.active_window
        if not win:
            win = SkydiveWindow(self)
        win.present()


def launch_gui() -> int:
    os.environ.setdefault("GSK_RENDERER", "cairo")
    os.environ.setdefault("VK_DRIVER_FILES", "/dev/null")
    os.environ.setdefault("VK_ICD_FILENAMES", "/dev/null")
    app = SkydiveApp()
    return app.run(None)
