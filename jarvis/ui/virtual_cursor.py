"""System-wide 100% click-through Jarvis Virtual AI Cursor overlay (GTK4/Cairo + XWayland).

Purely visual: uses X11 ShapeInput (0 rectangles) + non-focusable dock/above hints so
every real mouse click passes straight through to the user's apps underneath.
Stays hidden at 0% CPU until `vcursor_client.point(x, y, label, mode)` sends a UDP-style
Unix datagram packet, then glides smoothly at 60 FPS and fades out automatically.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import math
import os
import socket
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
from ..engine import vcursor_client

WIN_W = 360
WIN_H = 110
TIP_OFFSET_X = 28
TIP_OFFSET_Y = 28

MODE_COLORS = {
    "look": (0.00, 0.94, 1.00),      # Cyber Cyan
    "read": (0.00, 0.94, 1.00),
    "navigate": (0.00, 0.90, 1.00),
    "click": (0.22, 0.74, 0.98),     # Electric Sky
    "type": (0.00, 1.00, 0.65),      # Neon Emerald
    "scroll": (0.51, 0.55, 0.97),    # Soft Indigo
    "done": (0.13, 0.77, 0.37),      # Green
}

_libX11 = None
_libXext = None
_x_init_done = False


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int), ("data", ctypes.c_long * 5),
    ]


def _init_x() -> None:
    global _libX11, _libXext, _x_init_done
    if _x_init_done:
        return
    _x_init_done = True
    c_ulong = ctypes.c_ulong
    x11_name = ctypes.util.find_library("X11")
    if x11_name:
        _libX11 = ctypes.CDLL(x11_name)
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
            ctypes.c_void_p, c_ulong, c_ulong, c_ulong,
            ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
        ]
        _libX11.XMoveWindow.restype = ctypes.c_int
        _libX11.XMoveWindow.argtypes = [ctypes.c_void_p, c_ulong, ctypes.c_int, ctypes.c_int]
        _libX11.XSendEvent.restype = ctypes.c_int
        _libX11.XSendEvent.argtypes = [
            ctypes.c_void_p, c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p,
        ]
        _libX11.XFlush.restype = ctypes.c_int
        _libX11.XFlush.argtypes = [ctypes.c_void_p]

    xext_name = ctypes.util.find_library("Xext")
    if xext_name:
        _libXext = ctypes.CDLL(xext_name)
        _libXext.XShapeCombineRectangles.restype = None
        _libXext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p, c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]


def _setup_overlay_x11(disp, xid: int) -> None:
    """Set always-on-top, skip-taskbar/pager, and 100% click-through input shape."""
    if not _libX11 or not disp or not xid:
        return
    root = _libX11.XDefaultRootWindow(disp)

    def atom(name: str) -> int:
        return int(_libX11.XInternAtom(disp, name.encode("ascii"), False))

    # Empty ShapeInput (dest_kind=2, ShapeSet=0, Unsorted=0) => 100% click-through!
    if _libXext:
        try:
            _libXext.XShapeCombineRectangles(disp, xid, 2, 0, 0, None, 0, 0, 0)
        except Exception:
            pass

    # Skip taskbar, skip pager, stay above all windows
    xa_atom = 4
    states = (ctypes.c_ulong * 3)(
        atom("_NET_WM_STATE_ABOVE"),
        atom("_NET_WM_STATE_SKIP_TASKBAR"),
        atom("_NET_WM_STATE_SKIP_PAGER"),
    )
    _libX11.XChangeProperty(
        disp, xid, atom("_NET_WM_STATE"), xa_atom, 32, 0, ctypes.byref(states), 3
    )
    wtype = (ctypes.c_ulong * 1)(atom("_NET_WM_WINDOW_TYPE_UTILITY"))
    _libX11.XChangeProperty(
        disp, xid, atom("_NET_WM_WINDOW_TYPE"), xa_atom, 32, 0, ctypes.byref(wtype), 1
    )

    ev = _XClientMessageEvent()
    ev.type = 33
    ev.window = xid
    ev.message_type = atom("_NET_WM_STATE")
    ev.format = 32
    ev.data[0] = 1
    ev.data[1] = atom("_NET_WM_STATE_ABOVE")
    ev.data[2] = atom("_NET_WM_STATE_SKIP_TASKBAR")
    ev.data[3] = 1
    ev.data[4] = 0
    _libX11.XSendEvent(disp, root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
    _libX11.XFlush(disp)


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class VirtualCursorWindow(Gtk.ApplicationWindow):
    """Click-through floating holographic AI cursor owned by the GTK4 app."""

    def __init__(self, app):
        super().__init__(application=app, title="jarvis-virtual-cursor")
        _init_x()
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_focusable(False)
        self.set_can_target(False)
        self.set_default_size(WIN_W, WIN_H)
        self.add_css_class("orb-window")

        self._area = Gtk.DrawingArea()
        self._area.set_content_width(WIN_W)
        self._area.set_content_height(WIN_H)
        self._area.set_draw_func(self._draw)
        self.set_child(self._area)

        self._disp = None
        self._xid = 0
        self._cur_x = 960.0
        self._cur_y = 540.0
        self._tgt_x = 960.0
        self._tgt_y = 540.0
        self._label = "Looking here"
        self._mode = "look"
        self._alpha = 0.0
        self._ripple_t = -1.0
        self._hide_at = 0.0
        self._last_activity = time.monotonic()
        self._auto_hide_s = self._load_auto_hide_seconds()
        self._cfg_mtime = self._read_cfg_mtime()
        self._visible_active = False
        self._tick_id: int | None = None
        self._idle_watch_id: int | None = GLib.timeout_add_seconds(5, self._check_idle_hide)
        self._stop = threading.Event()
        self._sock: socket.socket | None = None

        self.connect("realize", self._on_realize)
        self.connect("map", self._on_realize)
        self.connect("close-request", lambda *_: True)
        self._start_listener()

    @staticmethod
    def _read_cfg_mtime() -> float:
        try:
            return paths.CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0.0

    @staticmethod
    def _load_auto_hide_seconds() -> int:
        try:
            cfg, _ = rkconfig.load()
            val = int((cfg.get("vcursor") or {}).get("auto_hide_seconds", 300))
            return max(0, min(3600, val))
        except Exception:
            return 300

    @staticmethod
    def _hide_winrects_cursor() -> None:
        try:
            from gi.repository import Gio

            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            bus.call_sync(
                "org.gnome.Shell",
                "/org/cua/WinRects",
                "org.cua.WinRects",
                "HideCursor",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except Exception:
            pass

    def _check_idle_hide(self) -> bool:
        if self._stop.is_set():
            return False
        mt = self._read_cfg_mtime()
        if mt != self._cfg_mtime:
            self._cfg_mtime = mt
            self._auto_hide_s = self._load_auto_hide_seconds()
        if self._auto_hide_s > 0:
            idle_for = time.monotonic() - self._last_activity
            if idle_for >= float(self._auto_hide_s):
                if self._visible_active:
                    self._force_hide()
                self._hide_winrects_cursor()
        return True

    def _refresh_xid(self) -> None:
        try:
            surf = self.get_surface()
            if surf and isinstance(surf, GdkX11.X11Surface):
                import warnings as _warnings
                with _warnings.catch_warnings():
                    _warnings.simplefilter("ignore", DeprecationWarning)
                    xid = int(surf.get_xid())
                if xid:
                    self._xid = xid
                if _libX11 and not self._disp:
                    self._disp = _libX11.XOpenDisplay(None)
                if self._disp and self._xid:
                    _setup_overlay_x11(self._disp, self._xid)
                try:
                    surf.set_input_region(cairo.Region())
                except Exception:
                    pass
        except Exception:
            pass

    def _on_realize(self, *_args) -> None:
        self._refresh_xid()

    def _start_listener(self) -> None:
        sock_p = vcursor_client.socket_path()
        try:
            sock_p.parent.mkdir(parents=True, exist_ok=True)
            if sock_p.exists():
                sock_p.unlink()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.bind(str(sock_p))
            os.chmod(sock_p, 0o600)
            s.settimeout(0.4)
            self._sock = s
        except OSError:
            return

        def _loop() -> None:
            while not self._stop.is_set() and self._sock is not None:
                try:
                    raw = self._sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    GLib.idle_add(self._apply_cmd, msg)

        threading.Thread(target=_loop, daemon=True, name="vcursor-ipc").start()

    def _apply_cmd(self, msg: dict) -> bool:
        try:
            cmd = str(msg.get("cmd") or "").lower()
            if cmd == "hide":
                self._hide_at = 0.0
                self._alpha = 0.0
                self._force_hide()
                self._hide_winrects_cursor()
                return False
            if cmd == "point":
                mt = self._read_cfg_mtime()
                if mt != self._cfg_mtime:
                    self._cfg_mtime = mt
                    self._auto_hide_s = self._load_auto_hide_seconds()
                self._last_activity = time.monotonic()
                x = float(msg.get("x", self._tgt_x))
                y = float(msg.get("y", self._tgt_y))
                self._tgt_x = max(0.0, min(3840.0, x))
                self._tgt_y = max(0.0, min(2160.0, y))
                if not self._visible_active:
                    # Start slightly offset so it glides visibly into position
                    self._cur_x = self._tgt_x - 36.0
                    self._cur_y = self._tgt_y - 24.0
                self._label = str(msg.get("label") or "Looking here")[:48]
                self._mode = str(msg.get("mode") or "look").lower()
                if msg.get("ripple"):
                    self._ripple_t = time.monotonic()
                ttl_s = max(0.8, min(12.0, float(msg.get("ttl_ms", 4500)) / 1000.0))
                if self._auto_hide_s > 0:
                    ttl_s = min(ttl_s, float(self._auto_hide_s))
                self._hide_at = time.monotonic() + ttl_s
                self._activate_overlay()
        except Exception:
            self._force_hide()
        return False

    def _force_hide(self) -> None:
        self._alpha = 0.0
        self._visible_active = False
        self._ripple_t = -1.0
        if self._tick_id is not None:
            try:
                GLib.source_remove(self._tick_id)
            except Exception:
                pass
            self._tick_id = None
        try:
            self._area.queue_draw()
        except Exception:
            pass
        try:
            self.set_visible(False)
        except Exception:
            pass

    def _activate_overlay(self) -> None:
        if not self._visible_active:
            self._visible_active = True
            self.set_visible(True)
            self._refresh_xid()
        if self._tick_id is None:
            self._tick_id = GLib.timeout_add(16, self._tick)

    def _move_window(self, x: float, y: float) -> None:
        try:
            if self._disp and self._xid and _libX11:
                wx = int(round(x - TIP_OFFSET_X))
                wy = int(round(y - TIP_OFFSET_Y))
                _libX11.XMoveWindow(self._disp, self._xid, wx, wy)
                _libX11.XFlush(self._disp)
        except Exception:
            pass

    def _tick(self) -> bool:
        try:
            now = time.monotonic()
            # Smooth critically-damped glide
            self._cur_x += (self._tgt_x - self._cur_x) * 0.28
            self._cur_y += (self._tgt_y - self._cur_y) * 0.28
            self._move_window(self._cur_x, self._cur_y)

            if now < self._hide_at:
                self._alpha = min(1.0, self._alpha + 0.16)
            else:
                self._alpha = max(0.0, self._alpha - 0.10)
                # Hard failsafe: never remain visible more than 1.2s past _hide_at
                if self._alpha <= 0.01 or now >= (self._hide_at + 1.2):
                    self._alpha = 0.0
                    self._visible_active = False
                    self.set_visible(False)
                    self._tick_id = None
                    return False

            self._area.queue_draw()
            return True
        except Exception:
            self._force_hide()
            return False

    def _draw(self, _area, cr, width: int, height: int) -> None:
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if self._alpha <= 0.01:
            return

        r, g, b = MODE_COLORS.get(self._mode, MODE_COLORS["look"])
        a = self._alpha
        tx, ty = float(TIP_OFFSET_X), float(TIP_OFFSET_Y)

        # Click/point ripple ring
        if self._ripple_t > 0:
            age = time.monotonic() - self._ripple_t
            if 0.0 <= age <= 0.65:
                prog = age / 0.65
                rad = 5.0 + prog * 22.0
                ra = (1.0 - prog) * 0.85 * a
                cr.set_source_rgba(r, g, b, ra)
                cr.set_line_width(2.4)
                cr.arc(tx, ty, rad, 0, math.tau)
                cr.stroke()
            else:
                self._ripple_t = -1.0

        # Soft radial halo around cursor tip
        pat = cairo.RadialGradient(tx, ty, 2.0, tx, ty, 24.0)
        pat.add_color_stop_rgba(0.0, r, g, b, 0.45 * a)
        pat.add_color_stop_rgba(1.0, r, g, b, 0.0)
        cr.set_source(pat)
        cr.arc(tx, ty, 24.0, 0, math.tau)
        cr.fill()

        # Glowing holographic RK-800 pointer arrow
        cr.save()
        cr.translate(tx, ty)
        cr.move_to(0, 0)
        cr.line_to(19, 9.5)
        cr.line_to(10.5, 12.2)
        cr.line_to(7.2, 21.0)
        cr.close_path()
        cr.set_source_rgba(r, g, b, 0.95 * a)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.95 * a)
        cr.set_line_width(1.7)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
        cr.restore()

        # Floating glass pill: [● JARVIS  <action label>]
        pill_x = tx + 20.0
        pill_y = ty + 16.0
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans Bold 9.5"))
        layout.set_text(f"JARVIS · {self._label}", -1)
        tw, th = layout.get_pixel_size()
        pill_w = min(width - pill_x - 8.0, tw + 34.0)
        pill_h = max(28.0, th + 12.0)

        _rounded_rect(cr, pill_x, pill_y, pill_w, pill_h, pill_h / 2.0)
        cr.set_source_rgba(0.03, 0.06, 0.11, 0.90 * a)
        cr.fill_preserve()
        cr.set_source_rgba(r, g, b, 0.85 * a)
        cr.set_line_width(1.5)
        cr.stroke()

        # Animated pulse dot inside pill
        pulse = 0.65 + 0.35 * math.sin(time.monotonic() * 6.5)
        cr.set_source_rgba(r, g, b, pulse * a)
        cr.arc(pill_x + 12.0, pill_y + pill_h / 2.0, 3.6, 0, math.tau)
        cr.fill()

        # Pill text
        cr.set_source_rgba(0.93, 0.99, 1.00, 0.96 * a)
        cr.move_to(pill_x + 22.0, pill_y + (pill_h - th) / 2.0)
        PangoCairo.show_layout(cr, layout)

    def shutdown(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            vcursor_client.socket_path().unlink(missing_ok=True)
        except OSError:
            pass
        if self._disp and _libX11:
            try:
                _libX11.XCloseDisplay(self._disp)
            except Exception:
                pass
            self._disp = None


def main() -> int:
    """Run the click-through Jarvis Virtual AI Cursor overlay as a lightweight desktop service."""
    import signal

    os.environ.setdefault("GDK_BACKEND", "x11")
    from .style import load_css

    class _VCursorApp(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="com.jarvis.rk800.vcursor", flags=0)
            self._win: VirtualCursorWindow | None = None

        def do_activate(self):
            load_css()
            if self._win is None:
                self._win = VirtualCursorWindow(self)
                # Realize once off-screen/hidden so X11 surface & input shape are ready immediately
                self._win.set_visible(False)

        def do_shutdown(self):
            if self._win is not None:
                self._win.shutdown()
                self._win = None
            Gtk.Application.do_shutdown(self)

    app = _VCursorApp()
    app.hold()  # stay alive with 0% CPU while window is hidden

    def _on_sig(_signum, _frame):
        GLib.idle_add(app.quit)

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    return int(app.run([]))


if __name__ == "__main__":
    raise SystemExit(main())
