"""Frameless 60 FPS Eilik / EMO Pet style OLED Robot Eyes Face (XWayland / GTK4).

Replaces the plain sphere orb with an ultra-expressive glowing robot eyes visor:
- Eyes-only OLED glass face (like Eilik AI & EMO GO / EMOPET)
- 14 animated emotions with spring physics: neutral, listening, live, thinking,
  speaking, happy, love (hearts), laugh, surprised, confused, angry, sad,
  sleepy (Zzz), wink, and dizzy (spinning spirals)
- Real touch/mouse reactions: click to toggle Live Talk, pet forehead for love/happy,
  poke rapidly for playful angry, shake while dragging for dizzy spirals
- Auto-reacts to Jarvis engine states, live voice RMS, and conversation sentiment
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import random
import re
import threading
import time

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkX11", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GdkX11, GLib, Gtk, Pango, PangoCairo

from .. import config as rkconfig
from .. import paths
from .style import load_css

# ---------------------------------------------------------------------------
# Palettes (kept exported so existing imports/tests remain 100% compatible)
# ---------------------------------------------------------------------------
PALETTES = {
    "cyan": {
        "eye": (0.08, 0.92, 1.00),
        "glow_start": (0.00, 0.90, 1.00, 0.38),
        "glow_end": (0.00, 0.90, 1.00, 0.0),
        "body_start": (0.20, 0.95, 1.00, 0.92),
        "body_end": (0.00, 0.15, 0.25, 0.95),
        "rim": (0.25, 0.95, 1.00, 0.65),
    },
    "teal": {
        "eye": (0.20, 0.96, 0.84),
        "glow_start": (0.31, 0.82, 0.77, 0.34),
        "glow_end": (0.31, 0.82, 0.77, 0.0),
        "body_start": (0.42, 0.95, 0.90, 0.92),
        "body_end": (0.04, 0.10, 0.18, 0.95),
        "rim": (0.35, 0.96, 0.88, 0.60),
    },
    "amber": {
        "eye": (1.00, 0.82, 0.28),
        "glow_start": (0.98, 0.78, 0.31, 0.34),
        "glow_end": (0.98, 0.78, 0.31, 0.0),
        "body_start": (0.99, 0.90, 0.42, 0.92),
        "body_end": (0.18, 0.10, 0.04, 0.95),
        "rim": (0.98, 0.85, 0.30, 0.60),
    },
    "mono": {
        "eye": (0.92, 0.96, 1.00),
        "glow_start": (0.7, 0.75, 0.85, 0.34),
        "glow_end": (0.6, 0.6, 0.6, 0.0),
        "body_start": (0.9, 0.9, 0.9, 0.92),
        "body_end": (0.2, 0.2, 0.2, 0.95),
        "rim": (0.85, 0.9, 0.98, 0.55),
    },
}

STATE_TINT = {
    "idle": (1.0, 1.0, 1.0),
    "listening": (0.35, 1.0, 0.75),
    "thinking": (1.0, 0.82, 0.32),
    "speaking": (0.20, 0.92, 1.0),
    "paused": (0.65, 0.55, 1.0),
    "error": (1.0, 0.32, 0.36),
    "confirming": (1.0, 0.65, 0.25),
    "dragging": (0.65, 0.85, 1.0),
}

# Emotion color overrides (RGB 0..1)
EMOTION_COLORS = {
    "neutral": None,  # uses selected palette eye color
    "listening": (0.15, 1.00, 0.78),
    "live": (0.12, 1.00, 0.72),
    "thinking": (1.00, 0.78, 0.26),
    "speaking": (0.12, 0.94, 1.00),
    "happy": (0.20, 0.98, 0.88),
    "love": (1.00, 0.30, 0.64),
    "laugh": (1.00, 0.84, 0.25),
    "surprised": (0.35, 0.96, 1.00),
    "confused": (0.72, 0.60, 1.00),
    "angry": (1.00, 0.22, 0.26),
    "sad": (0.36, 0.66, 1.00),
    "sleepy": (0.60, 0.52, 1.00),
    "wink": (0.20, 0.98, 1.00),
    "dizzy": (0.80, 0.42, 1.00),
}

# ---------------------------------------------------------------------------
# X11 positioning helper
# ---------------------------------------------------------------------------
_libX11 = None
_X11_init_done = False


def _init_x11():
    global _libX11, _X11_init_done
    if _X11_init_done:
        return
    libname = ctypes.util.find_library("X11")
    if not libname:
        return
    _libX11 = ctypes.CDLL(libname)
    c_ulong = ctypes.c_ulong
    _libX11.XOpenDisplay.restype = ctypes.c_void_p
    _libX11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    _libX11.XCloseDisplay.restype = ctypes.c_int
    _libX11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    _libX11.XDefaultRootWindow.restype = c_ulong
    _libX11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    _libX11.XInternAtom.restype = c_ulong
    _libX11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    _libX11.XChangeProperty.restype = ctypes.c_int
    _libX11.XChangeProperty.argtypes = [
        ctypes.c_void_p, c_ulong, c_ulong, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
    ]
    _libX11.XMoveResizeWindow.restype = ctypes.c_int
    _libX11.XMoveResizeWindow.argtypes = [
        ctypes.c_void_p, c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint,
    ]
    _libX11.XFlush.restype = ctypes.c_int
    _libX11.XFlush.argtypes = [ctypes.c_void_p]
    _libX11.XQueryPointer.restype = ctypes.c_int
    _libX11.XQueryPointer.argtypes = [
        ctypes.c_void_p, c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint),
    ]
    _libX11.XSendEvent.restype = ctypes.c_int
    _libX11.XSendEvent.argtypes = [
        ctypes.c_void_p, c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p,
    ]
    _libX11.XGetWindowProperty.restype = ctypes.c_int
    _libX11.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, c_ulong, c_ulong,
        ctypes.c_long, ctypes.c_long, ctypes.c_int, c_ulong,
        ctypes.POINTER(c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(c_ulong), ctypes.POINTER(c_ulong),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _libX11.XFree.restype = ctypes.c_int
    _libX11.XFree.argtypes = [ctypes.c_void_p]
    _X11_init_done = True


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int), ("data", ctypes.c_long * 5),
    ]


def _ewmh_send(disp, xid, msg_name: str, d0: int = 0, d1: int = 0, d2: int = 0, d3: int = 0, d4: int = 0):
    if not _libX11 or not disp or not xid:
        return
    root = _libX11.XDefaultRootWindow(disp)
    ev = _XClientMessageEvent()
    ev.type = 33
    ev.window = xid
    ev.message_type = _libX11.XInternAtom(disp, msg_name.encode(), False)
    ev.format = 32
    ev.data[0] = d0
    ev.data[1] = d1
    ev.data[2] = d2
    ev.data[3] = d3
    ev.data[4] = d4
    _libX11.XSendEvent(disp, root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
    _libX11.XFlush(disp)


def _ewmh_state_set(disp, xid, state_name: str, enabled: bool):
    if not _libX11 or not disp or not xid:
        return
    atom_state = _libX11.XInternAtom(disp, state_name.encode(), False)
    _ewmh_send(disp, xid, "_NET_WM_STATE", 1 if enabled else 0, atom_state, 0, 1, 0)


def _ewmh_above(disp, xid, enabled: bool = True):
    _ewmh_state_set(disp, xid, "_NET_WM_STATE_ABOVE", enabled)


def _ewmh_get_root_cardinal(disp, prop_name: str, default: int = 0) -> int:
    if not _libX11 or not disp:
        return default
    root = _libX11.XDefaultRootWindow(disp)
    atom = _libX11.XInternAtom(disp, prop_name.encode(), False)
    actual_type = ctypes.c_ulong()
    actual_format = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    prop = ctypes.c_void_p()
    rc = _libX11.XGetWindowProperty(
        disp, root, atom, 0, 1, 0, 6,
        ctypes.byref(actual_type), ctypes.byref(actual_format),
        ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop),
    )
    if rc == 0 and prop.value and nitems.value >= 1:
        try:
            return int(ctypes.cast(prop, ctypes.POINTER(ctypes.c_ulong)).contents.value)
        finally:
            _libX11.XFree(prop)
    return default


def _ewmh_set_sticky(disp, xid, sticky: bool):
    if not _libX11 or not disp or not xid:
        return
    _ewmh_state_set(disp, xid, "_NET_WM_STATE_STICKY", sticky)
    if sticky:
        _ewmh_send(disp, xid, "_NET_WM_DESKTOP", 0xFFFFFFFF, 1, 0, 0, 0)
    else:
        cur = _ewmh_get_root_cardinal(disp, "_NET_CURRENT_DESKTOP", 0)
        _ewmh_send(disp, xid, "_NET_WM_DESKTOP", cur, 1, 0, 0, 0)


def _ewmh_move_workspace(disp, xid, delta: int):
    if not _libX11 or not disp or not xid:
        return
    total = max(1, _ewmh_get_root_cardinal(disp, "_NET_NUMBER_OF_DESKTOPS", 2))
    cur = _ewmh_get_root_cardinal(disp, "_NET_CURRENT_DESKTOP", 0)
    target = max(0, min(total - 1, cur + delta))
    _ewmh_state_set(disp, xid, "_NET_WM_STATE_STICKY", False)
    _ewmh_send(disp, xid, "_NET_WM_DESKTOP", target, 1, 0, 0, 0)


def _ewmh_show_gnome_window_menu(disp, xid, rx: int, ry: int):
    if not _libX11 or not disp or not xid:
        return
    _ewmh_send(disp, xid, "_GTK_SHOW_WINDOW_MENU", 0, int(rx), int(ry), 0, 0)


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _detect_emotion_from_text(text: str, role: str = "assistant") -> str | None:
    t = (text or "").lower()
    if not t:
        return None
    if any(w in t for w in ("love", "thank you", "thanks", "awesome", "amazing", "best", "شكرا", "شكراً", "حبيبي", "ممتاز", "رائع", "يسلمو")):
        return "love"
    if any(w in t for w in ("haha", "hehe", "lol", "lmao", "funny", "joke", "ههه", "اضحك")):
        return "laugh"
    if any(w in t for w in ("error", "failed", "couldn't", "sorry", "unable", "can't", "عذراً", "فشل", "خطأ", "آسف")):
        return "sad"
    if any(w in t for w in ("shut up", "bad bot", "annoying", "stupid", "اسكت")):
        return "angry"
    if any(w in t for w in ("didn't catch", "nothing intelligible", "not sure", "don't know", "huh", "ما فهمت")):
        return "confused"
    if any(w in t for w in ("opened", "done", "all set", "complete", "hello", "hi!", "good morning", "good evening", "تم", "أهلاً", "مرحبا", "صباح الخير", "مساء الخير")):
        return "happy"
    return None


# ---------------------------------------------------------------------------
# Eilik / EMO Pet Robot Eyes Face Window (keeps class name OrbWindow for compat)
# ---------------------------------------------------------------------------
class OrbWindow(Gtk.ApplicationWindow):
    def __init__(self, app, cfg: dict):
        super().__init__(application=app, title="Jarvis")
        self.cfg = cfg
        orb_cfg = cfg.get("orb", {})

        # Floating style: "face" (EMO OLED visor) or "orb" (Liquid Glass circle)
        self.orb_style = str(orb_cfg.get("style", "face")).strip().lower()
        if self.orb_style not in ("face", "orb"):
            self.orb_style = "face"

        base = max(110, int(orb_cfg.get("size", 132)))
        self.size = base
        # Extra 44px top headroom exclusively for the floating DeskDive Thought Cloud
        self._cloud_slot = 44
        if self.orb_style == "orb":
            self.win_w = int(round(max(base * 1.48, 196)))
            self.win_h = int(round(base * 1.18)) + self._cloud_slot
        else:
            self.win_w = int(round(base * 1.72))
            self.win_h = int(round(base * 1.16)) + self._cloud_slot
        self.fps = 60 if not bool(orb_cfg.get("reduced_motion", False)) else 15
        self.opacity = max(0.35, min(1.0, float(orb_cfg.get("opacity", 0.97))))
        self.palette_name = orb_cfg.get("palette", "cyan")
        self.show_transcript = bool(orb_cfg.get("show_transcript", True))
        self.click_through = bool(orb_cfg.get("click_through", False))
        self.reduced_motion = bool(orb_cfg.get("reduced_motion", False))
        self.always_on_top = bool(orb_cfg.get("always_on_top", True))
        self.always_on_visible_workspace = bool(orb_cfg.get("always_on_visible_workspace", False))
        self._deskdive_text = ""
        self._deskdive_question = False
        self._glass_tx = self.win_w * 0.5
        self._glass_ty = self.win_h * 0.55
        self._glass_x = self._glass_tx
        self._glass_y = self._glass_ty
        self._glass_hover = 0.0
        self._glass_hover_target = 0.0

        load_css()
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_default_size(self.win_w, self.win_h)
        self.set_size_request(self.win_w, self.win_h)
        self.set_opacity(self.opacity)
        self.add_css_class("orb-window")

        self.drawing = Gtk.DrawingArea()
        self.drawing.add_css_class("orb-drawing")
        self.drawing.set_content_width(self.win_w)
        self.drawing.set_content_height(self.win_h)
        self.drawing.set_draw_func(self._draw)

        # Wrap DrawingArea in a real layout container (Gtk.Overlay) so GTK4
        # allocates and presents child Gtk.Popover context menus reliably!
        self._container = Gtk.Overlay()
        self._container.set_child(self.drawing)
        self.set_child(self._container)

        # Input controllers: drag, click/poke, pet/rub forehead, right-click emotion menu
        self._drag_start = None
        self._drag_win = (0, 0)
        self._dragged = False
        self._user_moved = False
        self._drag_threshold = 6
        self._popover: Gtk.Popover | None = None
        self._drag_last_pos = None
        self._shake_energy = 0.0
        self._click_times: list[float] = []
        self._pet_dist = 0.0
        self._last_hover: tuple[float, float] | None = None
        self._last_hover_ts = 0.0

        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.drawing.add_controller(drag)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_hover_motion)
        motion.connect("leave", self._on_hover_leave)
        self.drawing.add_controller(motion)

        right = Gtk.GestureClick()
        right.set_button(3)
        right.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        right.connect("pressed", self._on_right_click)
        self._container.add_controller(right)

        # Lifecycle
        self.connect("realize", self._on_realize)
        self.connect("close-request", self._on_close)
        self.connect("destroy", self._on_destroy)

        # Engine & emotion state
        self._state = "idle"
        self._source = ""
        self._text = ""
        self._detail = ""
        self._rms = 0.0
        self._smooth_rms = 0.0
        self._phase = 0.0
        self._last_activity_ts = time.monotonic()
        self._override_emotion: str | None = None
        self._override_until = 0.0

        # Blink & natural saccade timers
        now = time.monotonic()
        self._next_blink_ts = now + random.uniform(2.0, 4.5)
        self._blink_phase = 0.0       # 0 = open, 1 = closed
        self._blinking = False
        self._double_blink_pending = False
        self._next_saccade_ts = now + random.uniform(1.5, 3.8)
        self._target_gx = 0.0
        self._target_gy = 0.0

        # Spring-interpolated eye rig values
        base_col = PALETTES.get(self.palette_name, PALETTES["cyan"])["eye"]
        self._col = list(base_col)
        self._gx = 0.0
        self._gy = 0.0
        self._l_scale_x = 1.0
        self._l_scale_y = 1.0
        self._r_scale_x = 1.0
        self._r_scale_y = 1.0
        self._pop = 0.0  # transient bounce pop on emotion change

        self._animation_id: int | None = None
        self._xid = None
        self._disp = None
        self._win_x = 0
        self._win_y = 0
        self._conn = None
        self._sub_stop = threading.Event()

    # -------------------------------------------------------------------
    # Emotion selection & triggers
    # -------------------------------------------------------------------
    def trigger_emotion(self, emotion: str, duration: float = 3.2) -> bool:
        """Temporarily show a specific Eilik/EMO reaction (love, happy, angry, dizzy, etc.)."""
        self._override_emotion = emotion
        self._override_until = time.monotonic() + duration
        self._pop = 1.0
        self._last_activity_ts = time.monotonic()
        self.drawing.queue_draw()
        return False

    def _active_emotion(self) -> str:
        now = time.monotonic()
        if self._override_emotion and now < self._override_until:
            return self._override_emotion
        self._override_emotion = None

        if self._state == "paused":
            return "sleepy"
        if self._state == "error":
            return "sad"
        if self._state == "listening":
            return "live" if self._source == "live" else "listening"
        if self._state == "thinking":
            return "thinking"
        if self._state == "speaking":
            return "speaking"
        if self._state == "confirming":
            return "confused"
        # Auto-nap gently after 75s of quiet idle (like EMO / Eilik!)
        if now - self._last_activity_ts > 75.0:
            return "sleepy"
        return "neutral"

    # -------------------------------------------------------------------
    # 60 FPS Animation Physics Tick
    # -------------------------------------------------------------------
    def _animate(self) -> bool:
        if self._sub_stop.is_set() or not self.get_native():
            self._animation_id = None
            return False
        now = time.monotonic()
        dt = 1.0 / max(10, self.fps)
        self._phase += dt * 4.2
        self._smooth_rms += (self._rms - self._smooth_rms) * 0.35
        self._pop *= 0.84
        self._shake_energy *= 0.88

        emo = self._active_emotion()

        # Target eye color
        pal_eye = PALETTES.get(self.palette_name, PALETTES["cyan"])["eye"]
        tgt_col = EMOTION_COLORS.get(emo) or pal_eye
        for i in range(3):
            self._col[i] += (tgt_col[i] - self._col[i]) * 0.14

        # Natural blink state machine (skip on eyes that are already custom shapes)
        if emo in ("neutral", "listening", "live", "thinking", "speaking", "surprised", "confused", "angry", "sad"):
            if not self._blinking and now >= self._next_blink_ts:
                self._blinking = True
                self._blink_phase = 0.01
                self._double_blink_pending = (random.random() < 0.22 and emo == "neutral")
            if self._blinking:
                self._blink_phase += dt * 11.5
                if self._blink_phase >= 2.0:
                    self._blinking = False
                    self._blink_phase = 0.0
                    if self._double_blink_pending:
                        self._double_blink_pending = False
                        self._next_blink_ts = now + 0.14
                    else:
                        self._next_blink_ts = now + random.uniform(2.4, 5.2)
        else:
            self._blinking = False
            self._blink_phase = 0.0

        # Gaze saccades
        if emo == "thinking":
            self._target_gx = math.sin(self._phase * 0.75) * 0.58
            self._target_gy = -0.36 + math.cos(self._phase * 1.1) * 0.08
        elif emo == "sad":
            self._target_gx = math.sin(self._phase * 0.35) * 0.14
            self._target_gy = 0.32
        elif emo == "listening" or emo == "live":
            self._target_gx = math.sin(self._phase * 0.45) * 0.12
            self._target_gy = -0.06
        elif emo == "speaking":
            self._target_gx = math.sin(self._phase * 0.9) * 0.14
            self._target_gy = -0.04 - self._smooth_rms * 0.12
        elif emo == "neutral":
            if now >= self._next_saccade_ts:
                self._next_saccade_ts = now + random.uniform(1.8, 4.4)
                if random.random() < 0.35:
                    self._target_gx, self._target_gy = 0.0, 0.0
                else:
                    self._target_gx = random.uniform(-0.55, 0.55)
                    self._target_gy = random.uniform(-0.28, 0.22)
                # Occasional adorable spontaneous idle wink!
                if random.random() < 0.06 and now - self._last_activity_ts < 60.0:
                    self._override_emotion = "wink"
                    self._override_until = now + 0.85
        else:
            self._target_gx = 0.0
            self._target_gy = 0.0

        self._gx += (self._target_gx - self._gx) * 0.16
        self._gy += (self._target_gy - self._gy) * 0.16

        # Target left/right squash & stretch scales per emotion
        tlx = tly = trx = try_ = 1.0
        if emo == "surprised":
            tlx = trx = 1.16 + self._pop * 0.18
            tly = try_ = 1.24 + self._pop * 0.22
        elif emo in ("listening", "live"):
            tlx = trx = 1.06 + self._smooth_rms * 0.10
            tly = try_ = 1.10 + self._smooth_rms * 0.14
        elif emo == "speaking":
            bounce = self._smooth_rms * 0.24
            tlx = trx = 1.04 + bounce * 0.45
            tly = try_ = 0.94 + bounce * 0.75
        elif emo == "thinking":
            tlx, tly = 0.98, 0.82
            trx, try_ = 1.06, 1.02
        elif emo == "confused":
            tlx, tly = 1.18, 1.22
            trx, try_ = 0.78, 0.66
        elif emo == "angry":
            tlx = trx = 1.06
            tly = try_ = 0.86
        elif emo == "sad":
            tlx = trx = 0.96
            tly = try_ = 0.88
        elif emo == "love":
            beat = 1.0 + 0.10 * abs(math.sin(self._phase * 1.4))
            tlx = tly = trx = try_ = beat
        elif emo == "happy":
            hop = 1.0 + 0.07 * math.sin(self._phase * 2.1)
            tlx = trx = hop
            tly = try_ = 1.0 + 0.08 * math.cos(self._phase * 2.1)
        elif emo == "laugh":
            tlx = trx = 1.08
            tly = try_ = 0.82 + 0.14 * abs(math.sin(self._phase * 3.8))

        self._l_scale_x += (tlx - self._l_scale_x) * 0.22
        self._l_scale_y += (tly - self._l_scale_y) * 0.22
        self._r_scale_x += (trx - self._r_scale_x) * 0.22
        self._r_scale_y += (try_ - self._r_scale_y) * 0.22
        self._glass_x += (self._glass_tx - self._glass_x) * 0.18
        self._glass_y += (self._glass_ty - self._glass_y) * 0.18
        self._glass_hover += (self._glass_hover_target - self._glass_hover) * 0.14

        self.drawing.queue_draw()
        return True

    # -------------------------------------------------------------------
    # Rendering: OLED Visor + Glowing Expressive Robot Eyes
    # -------------------------------------------------------------------
    def _draw_deskdive_cloud(self, cr, w: int, body_top: float, r_col: float, g_col: float, b_col: float) -> None:
        """Draw a frosted Liquid Glass thought cloud above the widget ONLY during DeskDive."""
        if not (self.show_transcript and self._deskdive_text):
            return
        prefix = "? " if self._deskdive_question else "☁ "
        text = f"{prefix}{self._deskdive_text.strip()[:72]}"
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans Medium 8.5"))
        max_w = max(80, w - 24)
        layout.set_width(int(max_w * Pango.SCALE))
        layout.set_alignment(Pango.Alignment.CENTER)
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_height(-1)
        layout.set_text(text, -1)
        _ink, logical = layout.get_pixel_extents()

        bw = min(w - 10.0, max(72.0, logical.width + 22.0))
        bh = min(30.0, max(22.0, logical.height + 10.0))
        bx = (w - bw) / 2.0
        by = max(2.0, body_top - bh - 12.0)

        # Frosted thought cloud pill
        cr.save()
        _rounded_rect(cr, bx, by, bw, bh, bh / 2.0)
        bg = cairo.LinearGradient(bx, by, bx, by + bh)
        bg.add_color_stop_rgba(0.0, 0.12, 0.17, 0.26, 0.88)
        bg.add_color_stop_rgba(1.0, 0.06, 0.09, 0.15, 0.92)
        cr.set_source(bg)
        cr.fill_preserve()
        cr.set_line_width(1.1)
        cr.set_source_rgba(r_col, g_col, b_col, 0.45)
        cr.stroke()

        # Cute floating thought-cloud tail dots leading down to Jarvis
        cx = w / 2.0
        cr.set_source_rgba(0.82, 0.94, 1.0, 0.65)
        cr.arc(cx - 3.0, by + bh + 4.0, 2.7, 0, 2 * math.pi)
        cr.fill()
        cr.arc(cx + 2.0, by + bh + 8.5, 1.8, 0, 2 * math.pi)
        cr.fill()

        # Crisp text inside cloud
        tx = bx + (bw - max_w) / 2.0
        ty = by + (bh - logical.height) / 2.0
        cr.set_source_rgba(0.95, 0.98, 1.0, 0.96)
        cr.move_to(tx, ty)
        PangoCairo.show_layout(cr, layout)
        cr.restore()

    def _draw_liquid_orb(self, cr, w: int, h: int, emo: str, r_col: float, g_col: float, b_col: float, energy: float) -> None:
        """Compact circular Liquid Glass Orb theme."""
        body_top = float(self._cloud_slot)
        avail_h = max(72.0, h - body_top - 10.0)
        rad = min(w * 0.34, avail_h * 0.43)
        cx = w / 2.0
        cy = body_top + avail_h / 2.0
        pulse = 1.0 + energy * 0.10 + (0.03 * math.sin(self._phase * 1.6) if not self.reduced_motion else 0.0)
        r = rad * pulse

        # Outer ambient plasma glow
        glow = cairo.RadialGradient(cx, cy, r * 0.4, cx, cy, r * 1.55)
        glow.add_color_stop_rgba(0.0, r_col, g_col, b_col, 0.36 + energy * 0.28)
        glow.add_color_stop_rgba(0.55, r_col, g_col, b_col, 0.12 + energy * 0.10)
        glow.add_color_stop_rgba(1.0, r_col, g_col, b_col, 0.0)
        cr.set_source(glow)
        cr.arc(cx, cy, r * 1.55, 0, 2 * math.pi)
        cr.fill()

        # Glass sphere core
        cr.save()
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.clip()

        core = cairo.RadialGradient(cx - r * 0.28, cy - r * 0.30, r * 0.08, cx, cy, r * 1.08)
        core.add_color_stop_rgba(0.0, min(1.0, r_col + 0.42), min(1.0, g_col + 0.38), min(1.0, b_col + 0.35), 0.95)
        core.add_color_stop_rgba(0.42, r_col * 0.62, g_col * 0.72, b_col * 0.85, 0.92)
        core.add_color_stop_rgba(0.84, 0.05, 0.10, 0.18, 0.95)
        core.add_color_stop_rgba(1.0, 0.02, 0.04, 0.09, 0.98)
        cr.set_source(core)
        cr.paint()

        # Swirling liquid refraction sheen
        sx = cx + math.sin(self._phase * 0.9) * r * 0.22
        sy = cy + math.cos(self._phase * 0.7) * r * 0.18
        swirl = cairo.RadialGradient(sx, sy, 2.0, sx, sy, r * 0.85)
        swirl.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.26 + energy * 0.18)
        swirl.add_color_stop_rgba(0.55, r_col, g_col, b_col, 0.14)
        swirl.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
        cr.set_source(swirl)
        cr.paint()

        # Ultra-subtle top-offset specular highlight
        if self._glass_hover > 0.01:
            gy = self._glass_y - 18.0
            spec = cairo.RadialGradient(self._glass_x, gy, 2.0, self._glass_x, gy, r * 0.75)
            spec.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.09 * self._glass_hover)
            spec.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(spec)
            cr.paint()

        # Curved top liquid-glass specular dome arc
        dome = cairo.LinearGradient(cx, cy - r, cx, cy)
        dome.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.36)
        dome.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.set_source(dome)
        cr.save()
        cr.translate(cx, cy - r * 0.42)
        cr.scale(1.0, 0.56)
        cr.arc(0, 0, r * 0.72, 0, 2 * math.pi)
        cr.restore()
        cr.fill()
        cr.restore()

        # Crisp specular glass rim
        cr.set_line_width(1.6 + energy * 1.2)
        cr.set_source_rgba(min(1.0, r_col + 0.3), min(1.0, g_col + 0.3), min(1.0, b_col + 0.3), 0.65)
        cr.arc(cx, cy, r - 0.8, 0, 2 * math.pi)
        cr.stroke()

        self._draw_deskdive_cloud(cr, w, cy - r, r_col, g_col, b_col)

    def _draw(self, _area, cr, w, h):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        emo = self._active_emotion()
        r_col, g_col, b_col = self._col
        energy = self._smooth_rms if not self.reduced_motion else 0.0

        if self.orb_style == "orb":
            self._draw_liquid_orb(cr, w, h, emo, r_col, g_col, b_col, energy)
            return

        # Visor box occupies main area below the dedicated DeskDive thought-cloud headroom
        pad_x = 14.0
        pad_top = float(self._cloud_slot) + 4.0
        vw = max(80.0, w - pad_x * 2)
        vh = max(62.0, h - pad_top - 12.0)
        vx = (w - vw) / 2.0
        vy = pad_top
        vr = min(vh * 0.36, 36.0)

        # Playful micro-shake on angry / laugh / dizzy
        shake_x = shake_y = 0.0
        if emo == "angry":
            shake_x = math.sin(self._phase * 9.0) * 1.8
        elif emo == "laugh":
            shake_y = -abs(math.sin(self._phase * 4.0)) * 3.5
        elif emo == "happy":
            shake_y = -abs(math.sin(self._phase * 2.2)) * 2.2
        elif emo == "love":
            shake_x = math.sin(self._phase * 1.6) * 2.2
        vx += shake_x
        vy += shake_y

        # 1. Lightweight 2-pass feathered outer neon glow (locked 60 FPS, zero lag)
        aura_alpha = 0.24 + energy * 0.24 + (0.05 * math.sin(self._phase * 1.2) if emo in ("live", "listening") else 0.0)
        for spread, mult in ((9.0, 0.14), (4.0, 0.32)):
            cr.set_source_rgba(r_col, g_col, b_col, min(0.55, aura_alpha * mult))
            _rounded_rect(cr, vx - spread, vy - spread, vw + spread * 2, vh + spread * 2, vr + spread * 0.55)
            cr.fill()

        # 2. Sleek obsidian OLED visor screen body
        cr.save()
        _rounded_rect(cr, vx, vy, vw, vh, vr)
        cr.clip()

        bg = cairo.LinearGradient(vx, vy, vx, vy + vh)
        bg.add_color_stop_rgba(0.0, 0.045, 0.065, 0.105, 0.96)
        bg.add_color_stop_rgba(0.5, 0.020, 0.030, 0.055, 0.97)
        bg.add_color_stop_rgba(1.0, 0.012, 0.018, 0.032, 0.98)
        cr.set_source(bg)
        cr.paint()

        # Subtle top glass visor reflection + Fluid Glass cursor specular refraction
        glass = cairo.LinearGradient(vx, vy, vx, vy + vh * 0.44)
        glass.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.14)
        glass.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.set_source(glass)
        _rounded_rect(cr, vx + 4, vy + 3, vw - 8, vh * 0.42, vr * 0.85)
        cr.fill()

        if self._glass_hover > 0.01:
            gy = self._glass_y - 20.0
            rad = max(vw, vh) * 0.45
            spec = cairo.RadialGradient(self._glass_x, gy, 2.0, self._glass_x, gy, rad)
            spec.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.075 * self._glass_hover)
            spec.add_color_stop_rgba(0.45, r_col, g_col, b_col, 0.03 * self._glass_hover)
            spec.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(spec)
            cr.paint()

        # 3. Draw the expressive glowing eyes!
        cx = vx + vw / 2.0
        cy = vy + vh * 0.52
        eye_gap = vw * 0.23
        base_ew = vw * 0.255
        base_eh = vh * 0.50
        gaze_px = self._gx * vw * 0.085
        gaze_py = self._gy * vh * 0.10

        lx = cx - eye_gap + gaze_px
        rx = cx + eye_gap + gaze_px
        ly = cy + gaze_py
        ry = cy + gaze_py

        # Blink closure factor (0 = open, 1 = fully closed)
        blink_close = 0.0
        if self._blinking:
            blink_close = 1.0 - abs(1.0 - self._blink_phase)
            blink_close = max(0.0, min(1.0, blink_close))

        if emo == "love":
            self._draw_heart_eye(cr, lx, ly, base_ew * 0.62 * self._l_scale_x, r_col, g_col, b_col)
            self._draw_heart_eye(cr, rx, ry, base_ew * 0.62 * self._r_scale_x, r_col, g_col, b_col)
            self._draw_floating_hearts(cr, vx, vy, vw, vh, r_col, g_col, b_col)
        elif emo == "happy":
            self._draw_arc_eye(cr, lx, ly + 4, base_ew * 0.56 * self._l_scale_x, base_eh * 0.46 * self._l_scale_y, r_col, g_col, b_col, upward=True)
            self._draw_arc_eye(cr, rx, ry + 4, base_ew * 0.56 * self._r_scale_x, base_eh * 0.46 * self._r_scale_y, r_col, g_col, b_col, upward=True)
            self._draw_sparkles(cr, vx, vy, vw, vh, r_col, g_col, b_col)
        elif emo == "laugh":
            self._draw_chevron_eye(cr, lx, ly, base_ew * 0.52, base_eh * 0.34, r_col, g_col, b_col, left=True)
            self._draw_chevron_eye(cr, rx, ry, base_ew * 0.52, base_eh * 0.34, r_col, g_col, b_col, left=False)
            self._draw_sparkles(cr, vx, vy, vw, vh, r_col, g_col, b_col)
        elif emo == "dizzy":
            self._draw_spiral_eye(cr, lx, ly, base_ew * 0.52, r_col, g_col, b_col, spin=self._phase * 2.8)
            self._draw_spiral_eye(cr, rx, ry, base_ew * 0.52, r_col, g_col, b_col, spin=-self._phase * 2.8)
        elif emo == "sleepy":
            self._draw_arc_eye(cr, lx, ly + 4, base_ew * 0.50, base_eh * 0.22, r_col, g_col, b_col, upward=False)
            self._draw_arc_eye(cr, rx, ry + 4, base_ew * 0.50, base_eh * 0.22, r_col, g_col, b_col, upward=False)
            self._draw_zzz(cr, vx, vy, vw, vh, r_col, g_col, b_col)
        elif emo == "wink":
            self._draw_standard_eye(cr, lx, ly, base_ew, base_eh, r_col, g_col, b_col, blink=0.0, emo="happy_open")
            self._draw_arc_eye(cr, rx, ry + 3, base_ew * 0.52, base_eh * 0.36, r_col, g_col, b_col, upward=True)
            self._draw_sparkles(cr, vx, vy, vw, vh, r_col, g_col, b_col)
        else:
            # Standard squishy glowing OLED eyes with eyelids / expression cuts
            ew_l = base_ew * self._l_scale_x
            eh_l = base_eh * self._l_scale_y
            ew_r = base_ew * self._r_scale_x
            eh_r = base_eh * self._r_scale_y
            self._draw_standard_eye(
                cr, lx, ly, ew_l, eh_l, r_col, g_col, b_col,
                blink=blink_close, emo=emo, is_left=True, energy=energy,
            )
            self._draw_standard_eye(
                cr, rx, ry, ew_r, eh_r, r_col, g_col, b_col,
                blink=blink_close, emo=emo, is_left=False, energy=energy,
            )
            if emo == "thinking":
                self._draw_thinking_dots(cr, cx, vy + vh * 0.16, r_col, g_col, b_col)
            elif emo == "sad":
                self._draw_teardrop(cr, rx + ew_r * 0.32, ry + eh_r * 0.35, r_col, g_col, b_col)
            elif emo == "confused":
                self._draw_question_mark(cr, vx + vw * 0.86, vy + vh * 0.22, r_col, g_col, b_col)
            elif emo == "speaking":
                self._draw_voice_bars(cr, cx, vy + vh * 0.87, vw * 0.34, energy, r_col, g_col, b_col)
            elif emo == "live":
                # Tiny glowing LIVE indicator dot at top-right of visor
                cr.set_source_rgba(0.18, 1.0, 0.72, 0.55 + 0.40 * abs(math.sin(self._phase * 1.4)))
                cr.arc(vx + vw - 16.0, vy + 14.0, 3.4, 0, 2 * math.pi)
                cr.fill()

        cr.restore()

        # 4. Crisp neon glass border rim around visor
        cr.set_line_width(1.6 + energy * 1.0)
        cr.set_source_rgba(r_col, g_col, b_col, 0.45 + energy * 0.35)
        _rounded_rect(cr, vx + 0.8, vy + 0.8, vw - 1.6, vh - 1.6, vr)
        cr.stroke()

        # 5. Thought Cloud above visor (ONLY shown when DeskDive is active!)
        self._draw_deskdive_cloud(cr, w, vy, r_col, g_col, b_col)

    def _draw_standard_eye(
        self, cr, cx: float, cy: float, ew: float, eh: float,
        r: float, g: float, b: float, *,
        blink: float = 0.0, emo: str = "neutral", is_left: bool = True, energy: float = 0.0,
    ) -> None:
        # Apply blink squish vertically & slight horizontal widening
        eff_h = max(4.5, eh * (1.0 - blink * 0.92))
        eff_w = ew * (1.0 + blink * 0.14)
        rad = min(eff_w * 0.44, eff_h * 0.44)
        if emo == "surprised":
            rad = min(eff_w, eff_h) * 0.49
        x = cx - eff_w / 2.0
        y = cy - eff_h / 2.0

        # Only allocate an isolated Cairo group when an eyelid carve is active
        # (saves ~120 offscreen surface allocations/sec in idle/listening/live!).
        needs_mask = (
            emo in ("angry", "sad")
            or (emo == "speaking" and blink < 0.35)
            or (emo == "thinking" and is_left)
        )
        if needs_mask:
            cr.push_group()

        # Smooth true radial bloom behind the eye (zero stepped rings!)
        bloom_r = max(eff_w, eff_h) * 0.88
        bloom = cairo.RadialGradient(cx, cy, min(eff_w, eff_h) * 0.25, cx, cy, bloom_r)
        bloom.add_color_stop_rgba(0.0, r, g, b, 0.42)
        bloom.add_color_stop_rgba(0.55, r, g, b, 0.16)
        bloom.add_color_stop_rgba(1.0, r, g, b, 0.0)
        cr.set_source(bloom)
        cr.arc(cx, cy, bloom_r, 0, 2 * math.pi)
        cr.fill()

        # Core bright glowing OLED eye fill
        _rounded_rect(cr, x, y, eff_w, eff_h, rad)
        grad = cairo.LinearGradient(x, y, x, y + eff_h)
        grad.add_color_stop_rgba(0.0, min(1.0, r + 0.38), min(1.0, g + 0.34), min(1.0, b + 0.30), 1.0)
        grad.add_color_stop_rgba(0.45, r, g, b, 1.0)
        grad.add_color_stop_rgba(1.0, r * 0.78, g * 0.84, b * 0.92, 1.0)
        cr.set_source(grad)
        cr.fill()

        # Crisp OLED specular glint inside eye
        if blink < 0.45 and eff_h > 14.0:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.46)
            cr.arc(x + eff_w * 0.28, y + eff_h * 0.28, max(2.2, min(eff_w, eff_h) * 0.10), 0, 2 * math.pi)
            cr.fill()

        if not needs_mask:
            return

        # Transparent curved eyelid masks using OPERATOR_DEST_OUT (never paints black!)
        cr.save()
        cr.set_operator(cairo.OPERATOR_DEST_OUT)
        cr.set_source_rgba(1.0, 1.0, 1.0, 1.0)
        pad = bloom_r
        if emo == "angry":
            # Smooth V-slanted fierce brow carve
            cr.new_path()
            if is_left:
                cr.move_to(x - pad, y - pad)
                cr.line_to(x + eff_w + pad, y - pad)
                cr.line_to(x + eff_w + pad, y + eff_h * 0.48)
                cr.curve_to(cx + eff_w * 0.1, y + eff_h * 0.34, cx - eff_w * 0.2, y + eff_h * 0.18, x - pad, y + eff_h * 0.04)
            else:
                cr.move_to(x - pad, y - pad)
                cr.line_to(x + eff_w + pad, y - pad)
                cr.line_to(x + eff_w + pad, y + eff_h * 0.04)
                cr.curve_to(cx + eff_w * 0.2, y + eff_h * 0.18, cx - eff_w * 0.1, y + eff_h * 0.34, x - pad, y + eff_h * 0.48)
            cr.close_path()
            cr.fill()
        elif emo == "sad":
            # Soft outer-drooping sad lid carve
            cr.new_path()
            if is_left:
                cr.move_to(x - pad, y - pad)
                cr.line_to(x + eff_w + pad, y - pad)
                cr.line_to(x + eff_w + pad, y + eff_h * 0.02)
                cr.curve_to(cx + eff_w * 0.15, y + eff_h * 0.16, cx - eff_w * 0.2, y + eff_h * 0.32, x - pad, y + eff_h * 0.44)
            else:
                cr.move_to(x - pad, y - pad)
                cr.line_to(x + eff_w + pad, y - pad)
                cr.line_to(x + eff_w + pad, y + eff_h * 0.44)
                cr.curve_to(cx + eff_w * 0.2, y + eff_h * 0.32, cx - eff_w * 0.15, y + eff_h * 0.16, x - pad, y + eff_h * 0.02)
            cr.close_path()
            cr.fill()
        elif emo == "speaking" and blink < 0.35:
            # Smooth joyful bottom cheek curve
            push = eff_h * (0.18 + energy * 0.14)
            cr.arc(cx, y + eff_h + eff_w * 0.50 - push, eff_w * 0.72, math.pi, 2 * math.pi)
            cr.fill()
        elif emo == "thinking" and is_left:
            # Organic curved Eilik/EMO pondering eyebrow (NO harsh black bar!)
            cr.new_path()
            cr.move_to(x - pad, y - pad)
            cr.line_to(x + eff_w + pad, y - pad)
            cr.line_to(x + eff_w + pad, y + eff_h * 0.30)
            cr.curve_to(cx + eff_w * 0.25, y + eff_h * 0.24, cx - eff_w * 0.25, y + eff_h * 0.18, x - pad, y + eff_h * 0.22)
            cr.close_path()
            cr.fill()
        cr.restore()

        cr.pop_group_to_source()
        cr.paint()

    def _draw_arc_eye(
        self, cr, cx: float, cy: float, rx: float, ry: float,
        r: float, g: float, b: float, *, upward: bool = True,
    ) -> None:
        cr.save()
        cr.translate(cx, cy)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for lw, alpha in ((12.0, 0.14), (7.5, 0.34), (4.5, 1.0)):
            cr.set_line_width(lw)
            col = (min(1.0, r + 0.25), min(1.0, g + 0.25), min(1.0, b + 0.25)) if alpha == 1.0 else (r, g, b)
            cr.set_source_rgba(*col, alpha)
            cr.new_path()
            if upward:
                cr.move_to(-rx, ry * 0.35)
                cr.curve_to(-rx * 0.5, -ry * 1.05, rx * 0.5, -ry * 1.05, rx, ry * 0.35)
            else:
                cr.move_to(-rx, -ry * 0.35)
                cr.curve_to(-rx * 0.5, ry * 0.95, rx * 0.5, ry * 0.95, rx, -ry * 0.35)
            cr.stroke()
        cr.restore()

    def _draw_chevron_eye(
        self, cr, cx: float, cy: float, rx: float, ry: float,
        r: float, g: float, b: float, *, left: bool = True,
    ) -> None:
        cr.save()
        cr.translate(cx, cy)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for lw, alpha in ((11.0, 0.16), (6.8, 0.40), (4.2, 1.0)):
            cr.set_line_width(lw)
            cr.set_source_rgba(r, g, b, alpha)
            cr.new_path()
            if left:
                cr.move_to(-rx * 0.65, -ry)
                cr.line_to(rx * 0.65, 0)
                cr.line_to(-rx * 0.65, ry)
            else:
                cr.move_to(rx * 0.65, -ry)
                cr.line_to(-rx * 0.65, 0)
                cr.line_to(rx * 0.65, ry)
            cr.stroke()
        cr.restore()

    def _draw_heart_eye(self, cr, cx: float, cy: float, s: float, r: float, g: float, b: float) -> None:
        def _heart_path(scale: float):
            hs = s * scale
            cr.new_path()
            cr.move_to(0, hs * 0.72)
            cr.curve_to(-hs * 1.15, hs * 0.05, -hs * 0.95, -hs * 0.92, 0, -hs * 0.32)
            cr.curve_to(hs * 0.95, -hs * 0.92, hs * 1.15, hs * 0.05, 0, hs * 0.72)
            cr.close_path()

        cr.save()
        cr.translate(cx, cy + s * 0.08)
        for scale, alpha in ((1.28, 0.14), (1.14, 0.28), (1.0, 1.0)):
            _heart_path(scale)
            if alpha == 1.0:
                cr.set_source_rgba(min(1.0, r + 0.18), min(1.0, g + 0.15), min(1.0, b + 0.15), 1.0)
            else:
                cr.set_source_rgba(r, g, b, alpha)
            cr.fill()
        cr.restore()

    def _draw_spiral_eye(self, cr, cx: float, cy: float, radius: float, r: float, g: float, b: float, spin: float) -> None:
        cr.save()
        cr.translate(cx, cy)
        cr.rotate(spin)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for lw, alpha in ((7.0, 0.20), (3.4, 1.0)):
            cr.set_line_width(lw)
            cr.set_source_rgba(r, g, b, alpha)
            cr.new_path()
            steps = 44
            for i in range(steps):
                t = i / (steps - 1)
                ang = t * 4.5 * math.pi
                rad = t * radius
                px, py = math.cos(ang) * rad, math.sin(ang) * rad
                if i == 0:
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
        cr.restore()

    def _draw_sparkles(self, cr, vx: float, vy: float, vw: float, vh: float, r: float, g: float, b: float) -> None:
        pts = [(vx + vw * 0.14, vy + vh * 0.22, 0.0), (vx + vw * 0.86, vy + vh * 0.24, 2.0), (vx + vw * 0.50, vy + vh * 0.14, 4.0)]
        for px, py, off in pts:
            sz = 3.5 + 2.5 * abs(math.sin(self._phase * 2.4 + off))
            cr.set_source_rgba(1.0, 0.96, 0.72, 0.85)
            cr.set_line_width(1.6)
            cr.move_to(px - sz, py)
            cr.line_to(px + sz, py)
            cr.move_to(px, py - sz)
            cr.line_to(px, py + sz)
            cr.stroke()

    def _draw_floating_hearts(self, cr, vx: float, vy: float, vw: float, vh: float, r: float, g: float, b: float) -> None:
        for idx, frac_x in enumerate((0.16, 0.84)):
            rise = ((self._phase * 0.45 + idx * 0.5) % 1.0)
            px = vx + vw * frac_x + math.sin(self._phase * 2.0 + idx) * 3.0
            py = vy + vh * (0.42 - rise * 0.30)
            alpha = math.sin(rise * math.pi) * 0.85
            cr.set_source_rgba(r, g, b, alpha)
            cr.arc(px - 2.2, py, 2.3, 0, 2 * math.pi)
            cr.arc(px + 2.2, py, 2.3, 0, 2 * math.pi)
            cr.move_to(px - 4.3, py + 0.5)
            cr.line_to(px, py + 5.2)
            cr.line_to(px + 4.3, py + 0.5)
            cr.fill()

    def _draw_zzz(self, cr, vx: float, vy: float, vw: float, vh: float, r: float, g: float, b: float) -> None:
        for i in range(3):
            prog = (self._phase * 0.25 + i * 0.33) % 1.0
            px = vx + vw * 0.78 + i * 6.0
            py = vy + vh * (0.42 - prog * 0.34)
            alpha = math.sin(prog * math.pi) * 0.9
            cr.set_source_rgba(r, g, b, alpha)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(9.0 + i * 2.2)
            cr.move_to(px, py)
            cr.show_text("z" if i == 0 else "Z")

    def _draw_thinking_dots(self, cr, cx: float, cy: float, r: float, g: float, b: float) -> None:
        for i in range(3):
            bounce = math.sin(self._phase * 3.2 - i * 0.9) * 3.0
            alpha = 0.45 + 0.50 * max(0.0, math.sin(self._phase * 3.2 - i * 0.9))
            cr.set_source_rgba(r, g, b, alpha)
            cr.arc(cx + (i - 1) * 11.0, cy + bounce, 2.7, 0, 2 * math.pi)
            cr.fill()

    def _draw_teardrop(self, cr, px: float, py: float, r: float, g: float, b: float) -> None:
        drop = (self._phase * 0.45) % 1.0
        ty = py + drop * 16.0
        alpha = (1.0 - drop) * 0.9
        cr.set_source_rgba(0.45, 0.85, 1.0, alpha)
        cr.new_path()
        cr.move_to(px, ty - 5.0)
        cr.curve_to(px + 4.0, ty + 1.0, px + 3.5, ty + 5.0, px, ty + 5.0)
        cr.curve_to(px - 3.5, ty + 5.0, px - 4.0, ty + 1.0, px, ty - 5.0)
        cr.fill()

    def _draw_question_mark(self, cr, px: float, py: float, r: float, g: float, b: float) -> None:
        cr.set_source_rgba(r, g, b, 0.88)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(15.0)
        cr.move_to(px, py + math.sin(self._phase * 2.0) * 2.0)
        cr.show_text("?")

    def _draw_voice_bars(self, cr, cx: float, cy: float, width: float, energy: float, r: float, g: float, b: float) -> None:
        n = 7
        step = width / max(1, n - 1)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(2.6)
        for i in range(n):
            bx = cx - width / 2.0 + i * step
            dist = 1.0 - abs(i - (n - 1) / 2.0) / ((n - 1) / 2.0 + 0.3)
            bh = 2.0 + (3.5 + energy * 11.0) * dist * abs(math.sin(self._phase * 4.5 + i * 0.9))
            cr.set_source_rgba(r, g, b, 0.40 + energy * 0.55)
            cr.move_to(bx, cy - bh / 2.0)
            cr.line_to(bx, cy + bh / 2.0)
            cr.stroke()

    # -------------------------------------------------------------------
    # X11 realise / placement
    # -------------------------------------------------------------------
    def _on_realize(self, _w):
        surface = self.get_surface()
        try:
            self._xid = GdkX11.X11Surface.get_xid(surface)
        except Exception:
            self._xid = None

        if self._animation_id is None:
            self._last_tick_us = 0
            self._animation_id = self.drawing.add_tick_callback(self._on_frame_tick)
        self._start_subscriber()

        if not self._xid:
            return

        _init_x11()
        if not _libX11:
            return

        disp = _libX11.XOpenDisplay(None)
        if not disp:
            return
        self._disp = disp
        c_ulong = ctypes.c_ulong

        def atom(name):
            return _libX11.XInternAtom(disp, name.encode(), False)

        # Full GNOME Shell window integration: use NORMAL window type (no SKIP_PAGER)
        # so the Orb appears in GNOME Overview, can be dragged to other workspaces,
        # and responds cleanly to Always on Top / Always on Visible Workspace.
        t = atom("_NET_WM_WINDOW_TYPE")
        v = atom("_NET_WM_WINDOW_TYPE_NORMAL")
        val = c_ulong(v)
        _libX11.XChangeProperty(disp, self._xid, t, 4, 32, 0, ctypes.byref(val), 1)

        s = atom("_NET_WM_STATE")
        flags = []
        if self.always_on_visible_workspace:
            flags.append(atom("_NET_WM_STATE_STICKY"))
        if self.always_on_top:
            flags.append(atom("_NET_WM_STATE_ABOVE"))
        if flags:
            arr = (c_ulong * len(flags))(*flags)
            _libX11.XChangeProperty(disp, self._xid, s, 4, 32, 0, arr, len(flags))

        for delay in (150, 600, 1500):
            GLib.timeout_add(delay, self._assert_window_states)

        self._user_moved = False
        self._place_bottom_centre(disp)
        for delay in (60, 250, 800, 1600):
            GLib.timeout_add(delay, self._reposition)
        _libX11.XFlush(disp)

    def _assert_window_states(self) -> bool:
        if self._sub_stop.is_set():
            return False
        if self._disp and self._xid:
            if self.always_on_top:
                _ewmh_above(self._disp, self._xid, True)
            if self.always_on_visible_workspace:
                _ewmh_set_sticky(self._disp, self._xid, True)
        return False

    def _reposition(self) -> bool:
        if self._sub_stop.is_set():
            return False
        if self._popover is not None and self._popover.get_visible():
            return False
        if self._user_moved or not (self._disp and self._xid):
            return False
        self._place_bottom_centre(self._disp)
        return False

    def _place_bottom_centre(self, disp) -> None:
        cfg_x = int(self.cfg.get("orb", {}).get("x", -1))
        cfg_y = int(self.cfg.get("orb", {}).get("y", -1))
        if cfg_x >= 0 and cfg_y >= 0:
            self._win_x, self._win_y = cfg_x, cfg_y
            _libX11.XMoveResizeWindow(disp, self._xid, cfg_x, cfg_y, self.win_w, self.win_h)
            _libX11.XFlush(disp)
            return
        monitor = self._primary_monitor_geometry()
        if monitor:
            x = monitor.x + (monitor.width - self.win_w) // 2
            y = monitor.y + monitor.height - self.win_h - 32
        else:
            x, y = 100, 100
        self._win_x, self._win_y = int(x), int(y)
        _libX11.XMoveResizeWindow(disp, self._xid, x, y, self.win_w, self.win_h)
        _libX11.XFlush(disp)

    def _primary_monitor_geometry(self):
        display = self.get_display()
        if display is None:
            return None
        try:
            monitors = display.get_monitors()
            if monitors and monitors.get_n_items() > 0:
                mon = monitors.get_item(0)
                if mon is not None:
                    return mon.get_geometry()
        except Exception:
            pass
        return None

    # -------------------------------------------------------------------
    # Interactive Eilik / EMO Touch, Petting, Poking & Shake Reactions
    # -------------------------------------------------------------------
    def _on_hover_motion(self, _ctrl, x: float, y: float):
        now = time.monotonic()
        self._glass_tx = x
        self._glass_ty = y
        self._glass_hover_target = 1.0
        # Gentle petting across the top forehead -> Love / Happy reaction!
        if y < self.win_h * 0.42:
            if self._last_hover and (now - self._last_hover_ts) < 0.35:
                dx = x - self._last_hover[0]
                dy = y - self._last_hover[1]
                self._pet_dist += math.hypot(dx, dy)
                if self._pet_dist > 150.0:
                    self._pet_dist = 0.0
                    self.trigger_emotion("love" if random.random() < 0.55 else "happy", duration=2.8)
            self._last_hover = (x, y)
            self._last_hover_ts = now
        else:
            self._pet_dist *= 0.85

    def _on_hover_leave(self, _ctrl):
        self._pet_dist = 0.0
        self._last_hover = None
        self._glass_hover_target = 0.0

    def _pointer_root(self):
        if not (self._disp and _libX11 and self._xid):
            return None
        root = ctypes.c_ulong()
        child = ctypes.c_ulong()
        rx = ctypes.c_int()
        ry = ctypes.c_int()
        wx = ctypes.c_int()
        wy = ctypes.c_int()
        mask = ctypes.c_uint()
        ok = _libX11.XQueryPointer(
            self._disp, self._xid,
            ctypes.byref(root), ctypes.byref(child),
            ctypes.byref(rx), ctypes.byref(ry),
            ctypes.byref(wx), ctypes.byref(wy),
            ctypes.byref(mask),
        )
        if not ok:
            return None
        return rx.value, ry.value

    def _on_drag_begin(self, _gesture, _x, _y):
        self._drag_start = self._pointer_root() or (0, 0)
        self._drag_last_pos = self._drag_start
        self._drag_win = (self._win_x, self._win_y)
        self._dragged = False
        self._shake_energy = 0.0

    def _on_drag_update(self, _gesture, _ox, _oy):
        if self._drag_start is None:
            return
        pos = self._pointer_root()
        if not pos:
            return
        dx = pos[0] - self._drag_start[0]
        dy = pos[1] - self._drag_start[1]
        if not self._dragged and (dx * dx + dy * dy) >= self._drag_threshold ** 2:
            self._dragged = True
            self.trigger_emotion("surprised", duration=0.8)
        if not self._dragged or not (self._disp and self._xid):
            return
        if self._drag_last_pos:
            step = math.hypot(pos[0] - self._drag_last_pos[0], pos[1] - self._drag_last_pos[1])
            self._shake_energy += step
            if self._shake_energy > 650.0:
                self.trigger_emotion("dizzy", duration=2.6)
        self._drag_last_pos = pos
        nx = int(self._drag_win[0] + dx)
        ny = int(self._drag_win[1] + dy)
        _libX11.XMoveResizeWindow(self._disp, self._xid, nx, ny, self.win_w, self.win_h)
        _libX11.XFlush(self._disp)
        self._win_x, self._win_y = nx, ny

    def _on_drag_end(self, _gesture, _ox, _oy):
        was_dragged = self._dragged
        self._drag_start = None
        self._drag_last_pos = None
        self._dragged = False
        if was_dragged:
            self._user_moved = True
            self.cfg.setdefault("orb", {})["x"] = self._win_x
            self.cfg.setdefault("orb", {})["y"] = self._win_y
            try:
                # Reload fresh on-disk config first so dragging the face never clobbers other settings!
                fresh_cfg, _ = rkconfig.load()
                fresh_cfg.setdefault("orb", {})["x"] = self._win_x
                fresh_cfg.setdefault("orb", {})["y"] = self._win_y
                rkconfig.save(fresh_cfg)
            except Exception:
                pass
            return

        # Track rapid pokes (4+ clicks in 2.2s -> playful annoyed Eilik reaction!)
        now = time.monotonic()
        self._click_times = [t for t in self._click_times if now - t < 2.2]
        self._click_times.append(now)
        if len(self._click_times) >= 4:
            self._click_times.clear()
            self.trigger_emotion("angry", duration=2.4)
            return

        # Normal single click toggles Live Talk smoothly with cute surprised pop!
        self.trigger_emotion("surprised", duration=0.45)
        self._send_async({"cmd": "live_toggle"})

    def _save_orb_pref(self, key: str, value) -> None:
        self.cfg.setdefault("orb", {})[key] = value
        try:
            fresh_cfg, _ = rkconfig.load()
            fresh_cfg.setdefault("orb", {})[key] = value
            rkconfig.save(fresh_cfg)
        except Exception:
            pass

    def set_deskdive_bubble(self, text: str, *, is_question: bool = False) -> bool:
        """Show a floating thought cloud above Jarvis ONLY while DeskDive is active."""
        if self._sub_stop.is_set() or not self.get_native():
            return False
        self._deskdive_text = (text or "").strip()[:120]
        self._deskdive_question = bool(is_question) or ("?" in self._deskdive_text or "؟" in self._deskdive_text)
        if self._deskdive_text:
            self._last_activity_ts = time.monotonic()
        self.drawing.queue_draw()
        return False

    def _toggle_style(self) -> None:
        new_style = "orb" if self.orb_style == "face" else "face"
        self.orb_style = new_style
        self._save_orb_pref("style", new_style)
        self.trigger_emotion("happy", duration=1.4)
        self.drawing.queue_draw()

    def _toggle_always_on_top(self) -> None:
        self.always_on_top = not self.always_on_top
        self._save_orb_pref("always_on_top", self.always_on_top)
        if self._disp and self._xid:
            _ewmh_above(self._disp, self._xid, self.always_on_top)

    def _toggle_visible_workspace(self) -> None:
        self.always_on_visible_workspace = not self.always_on_visible_workspace
        self._save_orb_pref("always_on_visible_workspace", self.always_on_visible_workspace)
        if self._disp and self._xid:
            _ewmh_set_sticky(self._disp, self._xid, self.always_on_visible_workspace)

    def _move_workspace(self, delta: int) -> None:
        self.always_on_visible_workspace = False
        self._save_orb_pref("always_on_visible_workspace", False)
        if self._disp and self._xid:
            _ewmh_move_workspace(self._disp, self._xid, delta)

    def _open_gnome_window_menu(self) -> None:
        pos = self._pointer_root()
        if self._disp and self._xid:
            rx, ry = pos if pos else (self._win_x + 40, self._win_y + 40)
            _ewmh_show_gnome_window_menu(self._disp, self._xid, rx, ry)

    def _cleanup_popover(self, pop: Gtk.Popover) -> bool:
        try:
            if pop.get_parent() is not None:
                pop.unparent()
        except Exception:
            pass
        if self._popover is pop:
            self._popover = None
        return False

    def _on_right_click(self, gesture, _n, x, y):
        if gesture is not None:
            try:
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            except Exception:
                pass
        if self._popover is not None:
            old = self._popover
            self._popover = None
            try:
                old.popdown()
                if old.get_parent() is not None:
                    old.unparent()
            except Exception:
                pass

        menu = Gtk.Popover()
        menu.add_css_class("orb-context-menu")
        menu.set_autohide(True)
        menu.set_has_arrow(True)
        menu.set_cascade_popdown(True)
        menu.set_position(Gtk.PositionType.TOP)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(4)
        box.set_margin_bottom(4)
        box.set_margin_start(4)
        box.set_margin_end(4)

        def _add_item(label: str, fn):
            b = Gtk.Button(label=label)
            b.add_css_class("flat")
            b.add_css_class("orb-menu-item")
            b.set_halign(Gtk.Align.FILL)
            lbl_child = b.get_child()
            if isinstance(lbl_child, Gtk.Label):
                lbl_child.set_xalign(0.0)
            b.connect("clicked", lambda *_, f=fn, m=menu: (m.popdown(), f()))
            box.append(b)

        _add_item("Live Talk ON / OFF", lambda: self._send_async({"cmd": "live_toggle"}))
        _add_item("Open Jarvis Window", self._open_main_window)
        _add_item("Pause", lambda: self._send_async({"cmd": "pause"}))
        _add_item("Resume", lambda: self._send_async({"cmd": "resume"}))
        _add_item("Stop", lambda: self._send_async({"cmd": "stop"}))

        sep1 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep1.add_css_class("glass-sep")
        box.append(sep1)

        wlbl = Gtk.Label(label="Window · GNOME", xalign=0.0)
        wlbl.add_css_class("caption")
        wlbl.add_css_class("dim-label")
        wlbl.set_margin_start(8)
        wlbl.set_margin_top(2)
        box.append(wlbl)

        top_mark = "✓ " if self.always_on_top else "    "
        ws_mark = "✓ " if self.always_on_visible_workspace else "    "
        style_lbl = "Switch to Liquid Orb" if self.orb_style == "face" else "Switch to Robot Face"
        _add_item(style_lbl, self._toggle_style)
        _add_item(f"{top_mark}Always on Top", self._toggle_always_on_top)
        _add_item(f"{ws_mark}Always on Visible Workspace", self._toggle_visible_workspace)
        _add_item("Move to Workspace Left", lambda: self._move_workspace(-1))
        _add_item("Move to Workspace Right", lambda: self._move_workspace(1))
        _add_item("GNOME Window Menu…", self._open_gnome_window_menu)

        sep2 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep2.add_css_class("glass-sep")
        box.append(sep2)

        lbl = Gtk.Label(label="Reactions", xalign=0.0)
        lbl.add_css_class("caption")
        lbl.add_css_class("dim-label")
        lbl.set_margin_start(8)
        lbl.set_margin_top(2)
        box.append(lbl)

        grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        grid2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        for idx, (ename, emo_key) in enumerate([
            ("Happy", "happy"), ("Love", "love"), ("Laugh", "laugh"), ("Wink", "wink"), ("Surprised", "surprised"),
            ("Confused", "confused"), ("Angry", "angry"), ("Sad", "sad"), ("Sleepy", "sleepy"), ("Dizzy", "dizzy"),
        ]):
            eb = Gtk.Button(label=ename)
            eb.add_css_class("flat")
            eb.add_css_class("orb-menu-chip")
            eb.connect("clicked", lambda *_, ek=emo_key, m=menu: (m.popdown(), self.trigger_emotion(ek, duration=3.5)))
            (grid if idx < 5 else grid2).append(eb)
        box.append(grid)
        box.append(grid2)

        menu.set_child(box)
        menu.set_parent(self._container)
        rect = Gdk.Rectangle()
        rect.x = max(4, min(int(x), max(4, self.win_w - 4)))
        rect.y = max(4, min(int(y), max(4, self.win_h - 4)))
        rect.width = 1
        rect.height = 1
        menu.set_pointing_to(rect)
        menu.connect("closed", lambda m: GLib.idle_add(self._cleanup_popover, m))
        self._popover = menu
        # Ensure surface activation before presenting popup on XWayland
        self.present()
        menu.popup()

    def _open_main_window(self) -> None:
        app = self.get_application()
        if app and hasattr(app, "show_main_window"):
            app.show_main_window()

    def _send_async(self, msg: dict) -> None:
        def worker():
            from ..ipc import ClientConn

            c = ClientConn(str(paths.socket_path()))
            if c.connect(timeout=1.0):
                try:
                    c.send(msg)
                finally:
                    c.close()

        threading.Thread(target=worker, daemon=True, name="orb-ipc-send").start()

    # -------------------------------------------------------------------
    # Live engine subscription
    # -------------------------------------------------------------------
    def _start_subscriber(self) -> None:
        threading.Thread(target=self._sub_loop, daemon=True, name="orb-ipc-sub").start()

    def _sub_loop(self) -> None:
        from ..ipc import ClientConn

        while not self._sub_stop.is_set():
            conn = ClientConn(str(paths.socket_path()), on_push=self._on_push)
            if conn.connect(timeout=1.0):
                self._conn = conn
                while not self._sub_stop.is_set() and conn._sock is not None:
                    if not conn.send({"cmd": "ping"}):
                        break
                    self._sub_stop.wait(5.0)
                conn.close()
                self._conn = None
            self._sub_stop.wait(2.0)

    def _on_push(self, msg: dict):
        t = msg.get("type")
        if t == "wake":
            GLib.idle_add(self.trigger_emotion, "surprised", 0.55)
        elif t == "barge_in":
            GLib.idle_add(self.trigger_emotion, "surprised", 0.38)
        elif t == "interject":
            GLib.idle_add(self.trigger_emotion, "wink", 0.48)
        elif t == "state":
            GLib.idle_add(
                self.set_state,
                str(msg.get("state", "idle")),
                str(msg.get("text", "")),
                str(msg.get("detail", "")),
                float(msg.get("rms", 0.0) or 0.0),
                str(msg.get("source", "")),
            )
        elif t == "transcript":
            role = str(msg.get("role") or "")
            text = str(msg.get("text", ""))
            if role in ("user", "assistant") and text:
                GLib.idle_add(self._set_transcript, text, role)
        elif t == "error":
            GLib.idle_add(self.set_state, "error", "", str(msg.get("error", "")))

    def _set_transcript(self, text: str, role: str = "assistant") -> bool:
        if self._sub_stop.is_set() or not self.get_native():
            return False
        self._text = text[:160]
        self._last_activity_ts = time.monotonic()
        emo = _detect_emotion_from_text(text, role=role)
        if emo:
            self.trigger_emotion(emo, duration=2.4)
        self.drawing.queue_draw()
        return False

    # -------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------
    def set_state(self, state: str, text: str = "", detail: str = "", rms: float = 0.0, source: str = "") -> bool:
        if self._sub_stop.is_set() or not self.get_native():
            return False
        if state != self._state and state != "idle":
            self._last_activity_ts = time.monotonic()
        self._state = state
        self._source = source or self._source
        if text:
            self._text = text
        elif state == "idle":
            self._text = ""
        self._detail = detail
        self._rms = rms
        self.drawing.queue_draw()
        return False

    def shutdown(self) -> None:
        """Stop background threads, timers, and X11 handle cleanly before destroy."""
        self._on_destroy(self)

    def _on_close(self, _w):
        self.hide()
        return True

    def _on_frame_tick(self, _widget, frame_clock) -> bool:
        """Hardware-VSync locked 60 FPS frame tick (zero 5-FPS startup stutter)."""
        if self._sub_stop.is_set() or not self.get_native():
            self._animation_id = None
            return False
        ft = frame_clock.get_frame_time() if frame_clock is not None else 0
        if self.reduced_motion and self._last_tick_us and (ft - self._last_tick_us) < 60000:
            return True
        self._last_tick_us = ft
        return self._animate()

    def _on_destroy(self, _w):
        self._sub_stop.set()
        if self._animation_id is not None:
            try:
                self.drawing.remove_tick_callback(self._animation_id)
            except Exception:
                try:
                    GLib.source_remove(self._animation_id)
                except Exception:
                    pass
            self._animation_id = None
        if self._popover is not None:
            self._popover.unparent()
            self._popover = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._disp and _libX11:
            try:
                _libX11.XCloseDisplay(self._disp)
            except Exception:
                pass
            self._disp = None
