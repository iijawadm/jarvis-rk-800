"""Main GTK4 application window for Jarvis RK 800 (v5.0).

Fluid Glass edition:
- Interactive 60 FPS cursor-reactive Liquid Glass specular refraction backdrop
- Starts cleanly hidden (Orb + Tray only) when start_minimized=true, with
  Live Vision · DeskDive pre-warmed automatically in the background
- Voice Hub synced live to your active OpenCode session (zero internal chat)
- Clean About page: Jarvis RK 800 · Version 5.1 · Apache-2.0
- Full clean Kill-All shutdown when quitting Jarvis
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from .. import config as rkconfig
from .. import paths
from ..ipc import ClientConn
from .settings import SettingsWindow
from .style import load_css
from .wizard import WizardWindow

APP_ID = "com.jarvis.rk800"
APP_VERSION = "5.1"
APP_ICON_PATH = Path(__file__).resolve().parents[2] / "assets" / "icon" / "jarvis-rk-800-128.png"


class FluidGlassLayer(Gtk.DrawingArea):
    """60 FPS cursor-reactive Fluid Glass ambient & specular refraction layer."""

    def __init__(self) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_can_target(False)  # Never blocks clicks on widgets underneath
        self.set_draw_func(self._draw)

        self._tx = 260.0
        self._ty = 180.0
        self._x = 260.0
        self._y = 180.0
        self._hover = 0.0
        self._hover_target = 0.0
        self._phase = 0.0
        self._timer_id: int | None = None

    def start(self) -> None:
        if self._timer_id is None:
            self._timer_id = GLib.timeout_add(16, self._tick)

    def stop(self) -> None:
        if self._timer_id is not None:
            try:
                GLib.source_remove(self._timer_id)
            except Exception:
                pass
            self._timer_id = None

    def set_pointer(self, x: float, y: float, active: bool = True) -> None:
        self._tx = float(x)
        self._ty = float(y)
        self._hover_target = 1.0 if active else 0.0

    def _tick(self) -> bool:
        self._phase += 0.018
        dx = self._tx - self._x
        dy = self._ty - self._y
        dh = self._hover_target - self._hover
        self._x += dx * 0.14
        self._y += dy * 0.14
        self._hover += dh * 0.10
        if abs(dx) > 0.25 or abs(dy) > 0.25 or abs(dh) > 0.005 or self._hover > 0.01:
            self.queue_draw()
        return True

    def _draw(self, _area, cr, w: int, h: int) -> None:
        if w <= 0 or h <= 0:
            return
        # Soft top glass rim sheen
        rim = cairo.LinearGradient(0, 0, 0, min(90.0, h * 0.22))
        rim.add_color_stop_rgba(0.0, 0.78, 0.92, 1.0, 0.055)
        rim.add_color_stop_rgba(1.0, 0.78, 0.92, 1.0, 0.0)
        cr.set_source(rim)
        cr.rectangle(0, 0, w, min(90.0, h * 0.22))
        cr.fill()

        # Ultra-subtle Fluid Glass specular reflection positioned gently ABOVE the cursor
        if self._hover > 0.01:
            gx = self._x
            gy = self._y - 44.0
            r_outer = max(130.0, min(w, h) * 0.24)
            glow = cairo.RadialGradient(gx, gy, 2.0, gx, gy, r_outer)
            glow.add_color_stop_rgba(0.0, 0.82, 0.96, 1.0, 0.038 * self._hover)
            glow.add_color_stop_rgba(0.45, 0.30, 0.82, 0.98, 0.016 * self._hover)
            glow.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
            cr.set_source(glow)
            cr.paint()

            lens = cairo.RadialGradient(gx, gy - 8.0, 1.0, gx, gy, 44.0)
            lens.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.032 * self._hover)
            lens.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(lens)
            cr.paint()


class JarvisApp(Adw.Application):
    def __init__(
        self,
        cfg: dict,
        open_setup: bool = False,
        force_show: bool = False,
        initial_tab: str = "hub",
        open_pill: bool = False,
    ):
        super().__init__(application_id=APP_ID, flags=0)
        self.cfg = cfg
        self.orb = None
        self._main_window: Gtk.ApplicationWindow | None = None
        self._settings_win: SettingsWindow | None = None
        self._glass_layer: FluidGlassLayer | None = None
        self._skydive_panel = None
        self._skydive_pill = None
        self._initial_tab = initial_tab if initial_tab in ("hub", "skydive", "vision", "memory", "about") else "hub"
        self._open_pill = open_pill

        # Hub widgets
        self._status_dot: Gtk.Label | None = None
        self._status_title: Gtk.Label | None = None
        self._status_subtitle: Gtk.Label | None = None
        self._badge_label: Gtk.Label | None = None
        self._detail_label: Gtk.Label | None = None
        self._mute_btn: Gtk.ToggleButton | None = None
        self._live_btn: Gtk.ToggleButton | None = None
        self._start_engine_btn: Gtk.Button | None = None

        # OpenCode session sync widgets
        self._oc_follow_switch: Gtk.Switch | None = None
        self._oc_session_title: Gtk.Label | None = None
        self._oc_session_id_lbl: Gtk.Label | None = None
        self._oc_dropdown: Gtk.DropDown | None = None
        self._oc_sessions: list[dict] = []
        self._updating_oc_ui = False

        # Compact Voice Relay telemetry widgets
        self._relay_meta: Gtk.Label | None = None
        self._relay_heard: Gtk.Label | None = None
        self._relay_prompt: Gtk.Label | None = None
        self._relay_spoken: Gtk.Label | None = None
        self._notice_label: Gtk.Label | None = None

        self._mem_status: Gtk.Label | None = None
        self._vision_engine_pill: Gtk.Label | None = None
        self._poll_stop = threading.Event()
        self._push_conn: ClientConn | None = None
        self._open_setup = open_setup
        self._force_show = force_show
        self._updating_mute = False
        self._updating_live = False

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def do_activate(self):
        load_css()
        try:
            from ..skydive.ui import load_skydive_css

            load_skydive_css()
        except Exception as exc:
            print(f"[ui] skydive css unavailable: {exc}", file=sys.stderr)
        if self._main_window:
            self.show_main_window()
            if self._initial_tab != "hub" and self._initial_tab in self._nav_buttons:
                self._nav_buttons[self._initial_tab].set_active(True)
            if self._open_pill:
                self._open_skydive_pill()
            return

        # Open cleanly in foreground (never hide silently in background);
        # Live Vision starts DeskDive on demand the moment you click it.
        self._build_window(present=True)
        self._start_orb()
        self._start_status_poll()
        self._start_push_listener()
        self._refresh_opencode_sessions()

        if self._initial_tab != "hub" and self._initial_tab in self._nav_buttons:
            self._nav_buttons[self._initial_tab].set_active(True)
        if self._open_pill:
            self._open_skydive_pill()

        if self._open_setup or not self.cfg.get("app", {}).get("setup_complete", False):
            self.show_main_window()
            self._run_wizard()

    def show_main_window(self) -> None:
        if self._main_window:
            self._main_window.set_visible(True)
            self._main_window.present()

    def _active_engine_id(self) -> str:
        raw = str(self.cfg.get("app", {}).get("desktop_engine") or "").strip().lower()
        if raw in ("tine", "deskdive"):
            return raw
        dd = getattr(self, "_deskdive", None)
        if dd is not None and hasattr(dd, "active_engine"):
            try:
                eng = str(dd.active_engine() or "").strip().lower()
                if eng in ("tine", "deskdive"):
                    return eng
            except Exception:
                pass
        return "tine"

    def _engine_display_name(self, engine: str | None = None) -> str:
        eng = (engine or self._active_engine_id()).strip().lower()
        return "Tine" if eng == "tine" else "DeskDive"

    def _update_vision_engine_ui(self, engine: str | None = None) -> bool:
        eng = str(engine or self._active_engine_id()).strip().lower()
        if eng not in ("tine", "deskdive"):
            eng = self._active_engine_id()
        self.cfg.setdefault("app", {})["desktop_engine"] = eng
        label = "● Tine" if eng == "tine" else "● DeskDive"
        tip = (
            "Active engine: Tine (Zero-Popup Wayland)"
            if eng == "tine"
            else "Active engine: DeskDive (MCP ScreenCast)"
        )
        if self._vision_engine_pill is not None:
            self._vision_engine_pill.set_text(label)
            self._vision_engine_pill.set_tooltip_text(tip)
        return False

    def _auto_start_live_vision(self) -> None:
        """Warm up Live Vision immediately on startup/open with zero clicks."""
        def worker():
            dd = getattr(self, "_deskdive", None)
            if dd is None or not dd.available():
                return
            try:
                obs = dd.observe(max_size=(1280, 720))
                raw = obs.get("png")
                ms = obs.get("dt_ms", 0.0)
                win_title = (obs.get("window") or "")[:44]
                win_part = f" · {win_title}" if win_title else ""
                status = f"Live · {ms:.0f} ms{win_part}"
                eng = obs.get("engine")

                def _apply(
                    frame: bytes | None = raw,
                    st_text: str = status,
                    engine_id: str | None = eng,
                ) -> bool:
                    try:
                        if engine_id:
                            self._update_vision_engine_ui(str(engine_id))
                        if frame is not None and hasattr(self, "_vision_pic"):
                            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(frame))
                            self._vision_pic.set_paintable(tex)
                        if hasattr(self, "_vision_status"):
                            self._vision_status.set_text(st_text)
                    except Exception:
                        pass
                    return False

                GLib.idle_add(_apply)
            except Exception as exc:
                err_msg = str(exc)[:72]

                def _apply_err(msg: str = err_msg) -> bool:
                    if hasattr(self, "_vision_status"):
                        self._vision_status.set_text(f"Live Vision: {msg}")
                    return False

                GLib.idle_add(_apply_err)

        threading.Thread(target=worker, daemon=True, name="ui-deskdive-autostart").start()

    def do_shutdown(self):
        self._poll_stop.set()
        if self._glass_layer is not None:
            self._glass_layer.stop()
        vid = getattr(self, "_vision_timer_id", None)
        if vid:
            try:
                GLib.source_remove(vid)
            except Exception:
                pass
            self._vision_timer_id = None
        dd = getattr(self, "_deskdive", None)
        if dd is not None:
            try:
                dd.close()
            except Exception:
                pass
            self._deskdive = None
        if self._skydive_panel is not None:
            try:
                self._skydive_panel.shutdown()
            except Exception:
                pass
            self._skydive_panel = None
        if self._skydive_pill is not None:
            try:
                self._skydive_pill.destroy()
            except Exception:
                pass
            self._skydive_pill = None
        if self.orb:
            try:
                self.orb.shutdown()
            except Exception:
                pass
        if self._push_conn is not None:
            self._push_conn.close()
            self._push_conn = None
        Adw.Application.do_shutdown(self)

    # ------------------------------------------------------------------
    # window (Fluid Glass shell + native GNOME integration)
    # ------------------------------------------------------------------
    def _build_window(self, *, present: bool = True):
        win = Gtk.ApplicationWindow(application=self, title="Jarvis RK 800")
        win.set_default_size(900, 630)
        win.set_size_request(660, 480)
        win.add_css_class("jarvis-window")

        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        header.add_css_class("fluid-header")
        title = Gtk.Label(label="Jarvis RK 800")
        title.add_css_class("jarvis-wordmark")
        header.set_title_widget(title)
        win.set_titlebar(header)

        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)
        win.set_child(overlay)

        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        root.add_css_class("fluid-shell")
        overlay.set_child(root)

        # Interactive Fluid Glass specular layer on top (click-through)
        glass = FluidGlassLayer()
        overlay.add_overlay(glass)
        glass.start()
        self._glass_layer = glass

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: glass.set_pointer(x, y, True))
        motion.connect("leave", lambda _c: glass.set_pointer(glass._tx, glass._ty, False))
        win.add_controller(motion)

        # --- sidebar ---------------------------------------------------
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sidebar.add_css_class("fluid-sidebar")
        sidebar.set_margin_top(14)
        sidebar.set_margin_bottom(14)
        sidebar.set_margin_start(12)
        sidebar.set_margin_end(12)
        sidebar.set_size_request(208, -1)
        sidebar.set_hexpand(False)

        self._nav_buttons = {}
        nav = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for label, name in [
            ("Voice Hub", "hub"),
            ("Skydive", "skydive"),
            ("Live Vision", "vision"),
            ("Memory", "memory"),
            ("About", "about"),
        ]:
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("flat")
            btn.add_css_class("sidebar-button")
            btn.set_halign(Gtk.Align.FILL)
            btn.connect("toggled", self._on_nav_toggled, name)
            nav.append(btn)
            self._nav_buttons[name] = btn
        sidebar.append(nav)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.add_css_class("glass-sep")
        sep.set_margin_top(8)
        sep.set_margin_bottom(8)
        sidebar.append(sep)

        open_settings_btn = Gtk.Button(label="Settings")
        open_settings_btn.add_css_class("flat")
        open_settings_btn.add_css_class("sidebar-button")
        open_settings_btn.connect("clicked", lambda *_: self._open_settings())
        sidebar.append(open_settings_btn)

        float_skydive_btn = Gtk.Button(label="Float Skydive")
        float_skydive_btn.add_css_class("flat")
        float_skydive_btn.add_css_class("sidebar-button")
        float_skydive_btn.connect("clicked", lambda *_: self._open_skydive_pill())
        sidebar.append(float_skydive_btn)

        call_phone_btn = Gtk.Button(label="Ring My Phone")
        call_phone_btn.add_css_class("flat")
        call_phone_btn.add_css_class("sidebar-button")
        call_phone_btn.connect("clicked", lambda *_: self._ring_phone_now())
        sidebar.append(call_phone_btn)

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        sidebar.append(spacer)

        start_btn = Gtk.Button(label="Start Engine")
        start_btn.add_css_class("suggested-action")
        start_btn.add_css_class("glass-pill")
        start_btn.set_visible(False)
        start_btn.connect("clicked", lambda *_: self._start_engine_service())
        sidebar.append(start_btn)
        self._start_engine_btn = start_btn

        hide_btn = Gtk.Button(label="Hide Window")
        hide_btn.add_css_class("flat")
        hide_btn.add_css_class("sidebar-button")
        hide_btn.connect("clicked", lambda *_: win.hide())
        sidebar.append(hide_btn)

        quit_btn = Gtk.Button(label="Quit Jarvis")
        quit_btn.add_css_class("flat")
        quit_btn.add_css_class("sidebar-button")
        quit_btn.add_css_class("destructive-action")
        quit_btn.connect("clicked", lambda *_: self._quit_all())
        sidebar.append(quit_btn)

        root.append(sidebar)
        vsep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        vsep.add_css_class("glass-sep")
        root.append(vsep)

        # --- content ---------------------------------------------------
        self._stack = Gtk.Stack()
        self._stack.set_hexpand(True)
        self._stack.set_vexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(180)
        root.append(self._stack)

        self._stack.add_titled(self._build_voice_hub(), "hub", "Voice Hub")
        self._stack.add_titled(self._build_skydive_page(), "skydive", "Skydive")
        self._stack.add_titled(self._build_live_vision(), "vision", "Live Vision")
        self._stack.add_titled(self._build_memory(), "memory", "Memory")
        self._stack.add_titled(self._build_about(), "about", "About")
        self._stack.set_visible_child_name("hub")
        self._nav_buttons["hub"].set_active(True)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_window_key)
        win.add_controller(key_ctrl)

        win.connect("close-request", self._on_close_request)
        self._main_window = win
        if present:
            win.present()
        else:
            win.set_visible(False)

    def _on_nav_toggled(self, btn, name):
        if not btn.get_active():
            return
        self._stack.set_visible_child_name(name)
        for other, widget in self._nav_buttons.items():
            if other != name and widget.get_active():
                widget.set_active(False)
        if name == "vision":
            # Start DeskDive Live Vision immediately the instant the user clicks it
            self._auto_start_live_vision()
        elif name == "skydive" and self._skydive_panel is not None:
            GLib.idle_add(self._skydive_panel.focus_entry)

    def _on_window_key(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if (
            self._stack is not None
            and self._stack.get_visible_child_name() == "skydive"
            and self._skydive_panel is not None
        ):
            return self._skydive_panel.handle_key(keyval, state)
        return False

    def _build_skydive_page(self) -> Gtk.Widget:
        from ..skydive.ui import SkydivePanel

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(22)
        box.set_margin_bottom(22)
        box.set_margin_start(24)
        box.set_margin_end(24)
        scroll.set_child(box)

        panel = SkydivePanel(embedded=True, on_popout=self._open_skydive_pill)
        self._skydive_panel = panel
        box.append(panel)
        return scroll

    def _open_skydive_pill(self) -> None:
        if self._skydive_pill is not None:
            self._skydive_pill.present()
            return
        from ..skydive.ui import SkydiveWindow, load_skydive_css

        load_skydive_css()
        pill = SkydiveWindow(self, on_closed=self._on_skydive_pill_closed)
        self._skydive_pill = pill
        pill.present()

    def _on_skydive_pill_closed(self) -> None:
        self._skydive_pill = None

    def _on_close_request(self, win):
        self._quit_all()
        return True

    def _on_live_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._updating_live:
            return
        active = btn.get_active()
        btn.set_label("Live Talk: ON" if active else "Live Talk")
        self._send_ipc("live_start" if active else "live_stop")

    def _on_mute_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._updating_mute:
            return
        muted = btn.get_active()
        speak = not muted
        btn.set_icon_name(
            "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
        )
        self.cfg.setdefault("voice", {})["speak"] = speak
        self._send_ipc_payload({"cmd": "set", "section": "voice", "key": "speak", "value": speak})
        if muted:
            self._send_ipc("stop")

    def _set_notice(self, text: str) -> bool:
        if self._notice_label is not None:
            self._notice_label.set_text(text)
            self._notice_label.set_visible(bool(text))
        return False

    def _quit_all(self) -> None:
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        self._poll_stop.set()
        if self._glass_layer is not None:
            self._glass_layer.stop()
        dd = getattr(self, "_deskdive", None)
        if dd is not None:
            try:
                dd.close()
            except Exception:
                pass
            self._deskdive = None
        if self._skydive_panel is not None:
            try:
                self._skydive_panel.shutdown()
            except Exception:
                pass
            self._skydive_panel = None
        if self._skydive_pill is not None:
            try:
                self._skydive_pill.destroy()
            except Exception:
                pass
            self._skydive_pill = None
        if self.orb:
            try:
                self.orb.shutdown()
                self.orb.destroy()
            except Exception:
                pass
            self.orb = None
        close_cmd = Path.home() / ".local/bin/jarvis-close"
        if close_cmd.is_file():
            try:
                subprocess.Popen(
                    [str(close_cmd)],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass
        if self._main_window:
            try:
                self._main_window.destroy()
            except Exception:
                pass
            self._main_window = None
        self.quit()
        os._exit(0)

    def _ring_phone_now(self) -> None:
        self._set_notice("Ringing your Android phone…")

        def worker():
            try:
                from ..engine import phone_caller

                res = phone_caller.call_user(
                    "جارفس يتصل بك الآن من تطبيق الكمبيوتر!",
                    ring_phone=True,
                    include_voice=False,
                )
                msg = "Phone ring sent." if res.get("ok") else "Could not reach phone server."
                GLib.idle_add(self._set_notice, msg)
            except Exception as exc:
                GLib.idle_add(self._set_notice, f"Ring failed: {exc}")

        threading.Thread(target=worker, daemon=True, name="ui-ring-phone").start()

    def _start_engine_service(self) -> None:
        def worker():
            subprocess.run(
                ["systemctl", "--user", "start", "jarvis-rk-800.service", "jarvis-rk-800-tray.service"],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.8)
            self._poll_once()
            self._refresh_opencode_sessions()

        threading.Thread(target=worker, daemon=True, name="ui-start-engine").start()

    # ------------------------------------------------------------------
    # pages
    # ------------------------------------------------------------------
    def _build_voice_hub(self) -> Gtk.Widget:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(22)
        box.set_margin_bottom(22)
        box.set_margin_start(24)
        box.set_margin_end(24)
        scroll.set_child(box)

        # --- 1. Voice Control Card (Fluid Glass) -----------------------
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        hero.add_css_class("glass-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._status_dot = Gtk.Label(label="●")
        self._status_dot.add_css_class("status-dot")
        self._status_dot.add_css_class("status-idle")
        top_row.append(self._status_dot)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_col.set_hexpand(True)
        self._status_title = Gtk.Label(label="Voice Ready", xalign=0)
        self._status_title.add_css_class("hub-title")
        title_col.append(self._status_title)

        self._status_subtitle = Gtk.Label(label="Connecting…", xalign=0, wrap=True)
        self._status_subtitle.add_css_class("dim-label")
        title_col.append(self._status_subtitle)
        top_row.append(title_col)
        hero.append(top_row)

        self._badge_label = Gtk.Label(label="", xalign=0, wrap=True)
        self._badge_label.add_css_class("telemetry-line")
        hero.append(self._badge_label)

        self._detail_label = Gtk.Label(label="", xalign=0, wrap=True)
        self._detail_label.add_css_class("dim-label")
        self._detail_label.set_visible(False)
        hero.append(self._detail_label)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        actions.set_margin_top(6)

        self._live_btn = Gtk.ToggleButton(label="Live Talk")
        self._live_btn.add_css_class("suggested-action")
        self._live_btn.add_css_class("glass-pill")
        self._live_btn.connect("toggled", self._on_live_toggled)
        actions.append(self._live_btn)

        talk_btn = Gtk.Button(label="Talk Once")
        talk_btn.add_css_class("glass-pill")
        talk_btn.connect("clicked", lambda *_: self._send_ipc("talk"))
        actions.append(talk_btn)

        speak_on = bool(self.cfg.get("voice", {}).get("speak", True))
        mute_btn = Gtk.ToggleButton(
            icon_name="audio-volume-high-symbolic" if speak_on else "audio-volume-muted-symbolic",
            active=not speak_on,
        )
        mute_btn.set_tooltip_text("Mute / unmute voice")
        mute_btn.add_css_class("circular")
        mute_btn.add_css_class("glass-icon-btn")
        mute_btn.connect("toggled", self._on_mute_toggled)
        actions.append(mute_btn)
        self._mute_btn = mute_btn

        act_spacer = Gtk.Box()
        act_spacer.set_hexpand(True)
        actions.append(act_spacer)

        for label, cmd, css in [
            ("Pause", "pause", None),
            ("Resume", "resume", None),
            ("Stop", "stop", "destructive-action"),
        ]:
            b = Gtk.Button(label=label)
            b.add_css_class("glass-pill")
            if css:
                b.add_css_class(css)
            b.connect("clicked", lambda *_, c=cmd: self._send_ipc(c))
            actions.append(b)
        hero.append(actions)
        box.append(hero)

        # --- 2. Active OpenCode Session Card ---------------------------
        oc_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        oc_card.add_css_class("glass-card")

        oc_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        oc_eyebrow = Gtk.Label(label="ACTIVE OPENCODE SESSION", xalign=0)
        oc_eyebrow.add_css_class("section-eyebrow")
        oc_eyebrow.set_hexpand(True)
        oc_head.append(oc_eyebrow)

        follow_lbl = Gtk.Label(label="Auto-Follow")
        follow_lbl.add_css_class("caption")
        follow_lbl.add_css_class("dim-label")
        oc_head.append(follow_lbl)

        self._oc_follow_switch = Gtk.Switch()
        self._oc_follow_switch.set_active(bool(self.cfg.get("brain", {}).get("opencode_follow_active", False)))
        self._oc_follow_switch.connect("notify::active", self._on_oc_follow_toggled)
        oc_head.append(self._oc_follow_switch)
        oc_card.append(oc_head)

        self._oc_session_title = Gtk.Label(label="JARVIS RK 800 (Dedicated)", xalign=0, wrap=True)
        self._oc_session_title.add_css_class("title-3")
        oc_card.append(self._oc_session_title)

        self._oc_session_id_lbl = Gtk.Label(label="", xalign=0)
        self._oc_session_id_lbl.add_css_class("mono-dim")
        oc_card.append(self._oc_session_id_lbl)

        picker_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        picker_row.set_margin_top(4)
        self._oc_dropdown = Gtk.DropDown.new_from_strings([
            "Jarvis Dedicated Session (JARVIS RK 800)",
            "Auto-follow active OpenCode session",
        ])
        self._oc_dropdown.set_hexpand(True)
        self._oc_dropdown.connect("notify::selected", self._on_oc_dropdown_selected)
        picker_row.append(self._oc_dropdown)

        refresh_oc = Gtk.Button(label="Refresh")
        refresh_oc.add_css_class("glass-pill")
        refresh_oc.connect("clicked", lambda *_: self._refresh_opencode_sessions())
        picker_row.append(refresh_oc)
        oc_card.append(picker_row)
        box.append(oc_card)

        # --- 3. Live Voice Activity Card -------------------------------
        relay_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        relay_card.add_css_class("glass-card")

        relay_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        relay_title = Gtk.Label(label="LAST ACTIVITY", xalign=0)
        relay_title.add_css_class("section-eyebrow")
        relay_title.set_hexpand(True)
        relay_head.append(relay_title)

        self._relay_meta = Gtk.Label(label="Ready", xalign=1)
        self._relay_meta.add_css_class("mono-dim")
        relay_head.append(self._relay_meta)
        relay_card.append(relay_head)

        self._relay_heard = self._make_relay_row(relay_card, "HEARD", "—")
        self._relay_prompt = self._make_relay_row(relay_card, "SENT TO OPENCODE", "—")
        self._relay_spoken = self._make_relay_row(relay_card, "REPLY", "—")
        box.append(relay_card)

        self._notice_label = Gtk.Label(label="", xalign=0, wrap=True)
        self._notice_label.add_css_class("notice-banner")
        self._notice_label.set_visible(False)
        box.append(self._notice_label)
        return scroll

    @staticmethod
    def _make_relay_row(parent: Gtk.Box, label: str, initial: str) -> Gtk.Label:
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        row.add_css_class("relay-row")
        k = Gtk.Label(label=label, xalign=0)
        k.add_css_class("relay-key")
        v = Gtk.Label(label=initial, xalign=0, wrap=True, selectable=True)
        v.add_css_class("relay-val")
        row.append(k)
        row.append(v)
        parent.append(row)
        return v

    # ------------------------------------------------------------------
    # OpenCode session sync actions
    # ------------------------------------------------------------------
    def _refresh_opencode_sessions(self) -> None:
        def worker():
            items: list[dict] = []
            active: dict = {}
            c = ClientConn(str(paths.socket_path()))
            if c.connect(timeout=1.2):
                try:
                    res = c.request({"cmd": "sessions"}, timeout=2.0)
                    if res and res.get("type") == "sessions":
                        items = list(res.get("items") or [])
                        active = dict(res.get("active") or {})
                finally:
                    c.close()
            if not items:
                try:
                    from ..engine.brains import opencode as oc_brain

                    items = oc_brain.list_live_sessions(limit=20)
                    follow_cfg = bool(self.cfg.get("brain", {}).get("opencode_follow_active", False))
                    if not active:
                        if follow_cfg:
                            act = oc_brain.get_active_opencode_session()
                            if act:
                                active = {
                                    "id": act.get("id", ""),
                                    "title": act.get("title", ""),
                                    "follow_active": True,
                                    "dedicated": False,
                                }
                        else:
                            sid = oc_brain.load_shared_session_id() or ""
                            active = {
                                "id": sid,
                                "title": f"{oc_brain.SESSION_TITLE} (Dedicated)",
                                "follow_active": False,
                                "dedicated": True,
                            }
                except Exception:
                    pass
            GLib.idle_add(self._apply_sessions_list, items, active)

        threading.Thread(target=worker, daemon=True, name="ui-oc-sessions").start()

    def _apply_sessions_list(self, items: list[dict], active: dict) -> bool:
        self._oc_sessions = items
        self._apply_active_session(active)
        if self._oc_dropdown is None:
            return False
        self._updating_oc_ui = True
        try:
            labels = [
                "Jarvis Dedicated Session (JARVIS RK 800)",
                "Auto-follow active OpenCode session",
            ]
            follow = bool(active.get("follow_active", False))
            dedicated = bool(active.get("dedicated", not follow and not str(self.cfg.get("brain", {}).get("opencode_session_id") or "")))
            active_id = str(active.get("id") or "")
            sel_idx = 1 if follow else 0
            for idx, it in enumerate(items, start=2):
                sid = str(it.get("id") or "")
                title = str(it.get("title") or sid)[:52]
                short_id = sid[-8:] if len(sid) > 8 else sid
                labels.append(f"{title}  ({short_id})")
                if not follow and not dedicated and sid == active_id:
                    sel_idx = idx
            self._oc_dropdown.set_model(Gtk.StringList.new(labels))
            self._oc_dropdown.set_selected(sel_idx)
        finally:
            self._updating_oc_ui = False
        return False

    def _apply_active_session(self, info: dict) -> None:
        if not info:
            return
        sid = str(info.get("id") or "")
        title = str(info.get("title") or "JARVIS RK 800 (Dedicated)")
        follow = bool(info.get("follow_active", False))
        dedicated = bool(info.get("dedicated", False))
        if self._oc_session_title is not None:
            self._oc_session_title.set_text(title)
        if self._oc_session_id_lbl is not None:
            mode = "Auto-Follow Active" if follow else ("Dedicated Jarvis" if dedicated else "Pinned")
            self._oc_session_id_lbl.set_text(
                f"{mode} · {sid}" if sid else f"{mode} · Isolated from coding sessions"
            )
        if self._oc_follow_switch is not None and not self._updating_oc_ui:
            self._updating_oc_ui = True
            self._oc_follow_switch.set_active(follow)
            self._updating_oc_ui = False

    def _on_oc_follow_toggled(self, sw: Gtk.Switch, _pspec) -> None:
        if self._updating_oc_ui:
            return
        follow = bool(sw.get_active())
        self.cfg.setdefault("brain", {})["opencode_follow_active"] = follow
        self.cfg.setdefault("brain", {})["opencode_session_id"] = ""
        self._send_select_session(follow, "")

    def _on_oc_dropdown_selected(self, dd: Gtk.DropDown, _pspec) -> None:
        if self._updating_oc_ui:
            return
        idx = int(dd.get_selected())
        if idx == 0:
            self._send_select_session(False, "")
            return
        if idx == 1:
            self._send_select_session(True, "")
            return
        pos = idx - 2
        if 0 <= pos < len(self._oc_sessions):
            sid = str(self._oc_sessions[pos].get("id") or "")
            self._send_select_session(False, sid)

    def _send_select_session(self, follow: bool, sid: str) -> None:
        def worker():
            c = ClientConn(str(paths.socket_path()))
            if c.connect(timeout=1.5):
                try:
                    res = c.request(
                        {"cmd": "select_session", "follow_active": follow, "session_id": sid},
                        timeout=2.0,
                    )
                    if res and res.get("active"):
                        GLib.idle_add(self._apply_active_session, res["active"])
                        return
                finally:
                    c.close()
            self.cfg.setdefault("brain", {})["opencode_follow_active"] = follow
            self.cfg.setdefault("brain", {})["opencode_session_id"] = "" if follow else sid
            rkconfig.save(self.cfg)
            self._refresh_opencode_sessions()

        threading.Thread(target=worker, daemon=True, name="ui-select-oc").start()

    def _apply_relay(self, info: dict) -> bool:
        if not info:
            return False
        status = str(info.get("status") or "").capitalize()
        ms = info.get("latency_ms")
        ms_txt = f" · {ms:.0f} ms" if isinstance(ms, (int, float)) and ms > 0 else ""
        if self._relay_meta is not None and status:
            self._relay_meta.set_text(f"{status}{ms_txt}")
        if self._relay_heard is not None and info.get("heard"):
            self._relay_heard.set_text(str(info["heard"]))
        if self._relay_prompt is not None:
            prompt = str(info.get("prompt") or "")
            self._relay_prompt.set_text(prompt if prompt else "Direct voice reply")
        if self._relay_spoken is not None:
            spoken = str(info.get("spoken") or info.get("ack") or "")
            if spoken:
                self._relay_spoken.set_text(spoken)
        return False

    # ------------------------------------------------------------------
    # Live Vision page (auto-warmed DeskDive + crisp Send button)
    # ------------------------------------------------------------------
    def _build_live_vision(self) -> Gtk.Widget:
        from ..engine.deskdive_bridge import DeskDiveLiveClient

        self._deskdive = DeskDiveLiveClient()

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(20)
        box.set_margin_bottom(20)
        box.set_margin_start(22)
        box.set_margin_end(22)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title = Gtk.Label(label="Live Vision", xalign=0)
        title.add_css_class("hub-title")
        head.append(title)

        self._vision_engine_pill = Gtk.Label(label="", xalign=0.5)
        self._vision_engine_pill.add_css_class("vision-engine-pill")
        self._vision_engine_pill.set_valign(Gtk.Align.CENTER)
        head.append(self._vision_engine_pill)
        self._update_vision_engine_ui(self._active_engine_id())

        head_spacer = Gtk.Box()
        head_spacer.set_hexpand(True)
        head.append(head_spacer)

        self._vision_status = Gtk.Label(label="Starting Live Vision…", xalign=1)
        self._vision_status.add_css_class("mono-dim")
        head.append(self._vision_status)
        box.append(head)

        frame_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame_wrap.add_css_class("vision-frame")
        frame_wrap.set_vexpand(True)
        frame_wrap.set_hexpand(True)

        self._vision_pic = Gtk.Picture()
        self._vision_pic.set_vexpand(True)
        self._vision_pic.set_hexpand(True)
        self._vision_pic.set_can_shrink(True)
        frame_wrap.append(self._vision_pic)
        box.append(frame_wrap)

        self._vision_loading = False

        def _apply_frame_ui(raw: bytes | None, status_text: str, engine_id: str | None = None) -> bool:
            self._vision_loading = False
            if self._poll_stop.is_set():
                return False
            try:
                if engine_id:
                    self._update_vision_engine_ui(engine_id)
                if raw is not None:
                    tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(raw))
                    self._vision_pic.set_paintable(tex)
                if not getattr(self, "_vision_busy", False):
                    self._vision_status.set_text(status_text)
            except Exception:
                pass
            return False

        def _load_frame_bg() -> None:
            raw: bytes | None = None
            status_text = "Live Vision offline"
            engine_id: str | None = None
            dd = getattr(self, "_deskdive", None)
            if dd is not None and dd.available():
                try:
                    obs = dd.observe(max_size=(1280, 720))
                    raw = obs["png"]
                    ms = obs["dt_ms"]
                    engine_id = str(obs.get("engine") or "") or None
                    win_title = (obs.get("window") or "")[:44]
                    win_part = f" · {win_title}" if win_title else ""
                    status_text = f"Live · {ms:.0f} ms{win_part}"
                except Exception as exc:
                    status_text = f"Live Vision: {str(exc)[:80]}"
            GLib.idle_add(_apply_frame_ui, raw, status_text, engine_id)

        def _refresh_live_frame() -> bool:
            if self._poll_stop.is_set():
                return False
            try:
                if (
                    not self._vision_loading
                    and not getattr(self, "_vision_busy", False)
                    and self._main_window
                    and self._main_window.is_visible()
                    and self._stack
                    and self._stack.get_visible_child_name() == "vision"
                ):
                    self._vision_loading = True
                    threading.Thread(target=_load_frame_bg, daemon=True, name="ui-deskdive-frame").start()
            except Exception:
                self._vision_loading = False
            return True

        self._vision_timer_id = GLib.timeout_add(650, _refresh_live_frame)
        return box

    def _set_orb_deskdive(self, text: str) -> None:
        if self.orb is not None and hasattr(self.orb, "set_deskdive_bubble"):
            GLib.idle_add(self.orb.set_deskdive_bubble, text)

    def _set_vision_feedback(self, text: str) -> bool:
        if hasattr(self, "_vision_status"):
            self._vision_status.set_text(text[:110])
        if hasattr(self, "_vision_output"):
            self._vision_output.set_text(text)
            self._vision_output.set_visible(bool(text))
        return False

    def _on_deskdive_run_submit(self, *_args) -> None:
        if not hasattr(self, "_vision_entry"):
            return
        prompt = self._vision_entry.get_text().strip()
        if not prompt:
            return
        self._vision_entry.set_text("")
        self._vision_busy = True
        self._set_vision_feedback(f"Running: {prompt[:120]}…")
        self._set_orb_deskdive(prompt)

        def _progress(msg: str) -> None:
            GLib.idle_add(self._set_vision_feedback, msg[:160])
            self._set_orb_deskdive(msg)

        def worker():
            eng_name = self._engine_display_name()
            try:
                dd = getattr(self, "_deskdive", None)
                if dd is None:
                    GLib.idle_add(self._set_vision_feedback, f"{eng_name} is not initialized.")
                    return
                ok, msg = dd.run_task(prompt, on_progress=_progress)
                prefix = "Done: " if ok else "Error: "
                GLib.idle_add(self._set_vision_feedback, (prefix + msg)[:220])
                self._set_orb_deskdive(msg)
                time.sleep(2.4)
                self._set_orb_deskdive("")
            except Exception as exc:
                GLib.idle_add(self._set_vision_feedback, f"{eng_name} error: {exc}")
                self._set_orb_deskdive("")
            finally:
                self._vision_busy = False

        threading.Thread(target=worker, daemon=True, name="ui-deskdive-task").start()

    def _on_deskdive_stop(self, *_args) -> None:
        self._vision_busy = False
        self._set_orb_deskdive("")
        dd = getattr(self, "_deskdive", None)
        if dd is not None:
            threading.Thread(target=dd.stop_task, daemon=True, name="ui-deskdive-stop").start()
        self._set_vision_feedback("Stopped.")

    def _on_visual_click_submit(self, *_args) -> None:
        if not hasattr(self, "_vision_entry"):
            return
        target = self._vision_entry.get_text().strip()
        if not target:
            return
        self._vision_entry.set_text("")
        self._vision_busy = True
        self._set_vision_feedback(f"Locating: {target}…")
        self._set_orb_deskdive(f"Finding {target}…")

        def worker():
            try:
                from ..engine.actions import desktop as desk

                _ok, msg = desk.find_and_click_visual(target, clicks=1)
                GLib.idle_add(self._set_vision_feedback, msg[:180])
                self._set_orb_deskdive(msg)
                time.sleep(2.0)
                self._set_orb_deskdive("")
            except Exception as exc:
                GLib.idle_add(self._set_vision_feedback, f"Error: {exc}")
                self._set_orb_deskdive("")
            finally:
                self._vision_busy = False

        threading.Thread(target=worker, daemon=True, name="ui-visual-click").start()

    # ------------------------------------------------------------------
    # Memory & Clean About (v5.1 · Apache-2.0)
    # ------------------------------------------------------------------
    def _build_memory(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(20)
        box.set_margin_bottom(20)
        box.set_margin_start(22)
        box.set_margin_end(22)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Memory", xalign=0)
        title.add_css_class("hub-title")
        title.set_hexpand(True)
        head.append(title)

        self._mem_status = Gtk.Label(label="")
        self._mem_status.add_css_class("mono-dim")
        head.append(self._mem_status)

        refresh = Gtk.Button(label="Refresh")
        refresh.add_css_class("glass-pill")
        refresh.connect("clicked", lambda *_: self._load_memory())
        head.append(refresh)

        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        save_btn.add_css_class("glass-pill")
        save_btn.connect("clicked", lambda *_: self._save_memory())
        head.append(save_btn)
        box.append(head)

        self._mem_view = Gtk.TextView(editable=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._mem_view.set_monospace(True)
        scrolled = Gtk.ScrolledWindow(child=self._mem_view)
        scrolled.add_css_class("glass-card")
        scrolled.set_vexpand(True)
        box.append(scrolled)

        self._load_memory()
        return box

    def _load_memory(self):
        try:
            from ..engine.memory import Memory

            text = Memory().read()
        except Exception as exc:
            text = f"Could not read memory: {exc}"
        self._mem_view.get_buffer().set_text(text or "(memory is empty)")
        if self._mem_status:
            self._mem_status.set_text("")

    def _save_memory(self):
        try:
            from ..engine.memory import Memory

            buf = self._mem_view.get_buffer()
            content = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
            ok = Memory().replace(content)
            if self._mem_status:
                self._mem_status.set_text("Saved." if ok else "Save failed.")
        except Exception as exc:
            if self._mem_status:
                self._mem_status.set_text(f"Error: {exc}")

    def _build_about(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.set_hexpand(True)
        outer.set_vexpand(True)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        card.add_css_class("glass-card")
        card.add_css_class("about-card")
        card.set_halign(Gtk.Align.CENTER)

        if APP_ICON_PATH.is_file():
            icon_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            icon_wrap.add_css_class("about-icon-ring")
            icon_wrap.set_halign(Gtk.Align.CENTER)
            pic = Gtk.Picture.new_for_filename(str(APP_ICON_PATH))
            pic.set_size_request(92, 92)
            pic.set_can_shrink(True)
            icon_wrap.append(pic)
            card.append(icon_wrap)

        name_lbl = Gtk.Label(label="Jarvis RK 800")
        name_lbl.add_css_class("about-title")
        card.append(name_lbl)

        ver_lbl = Gtk.Label(label=f"Version {APP_VERSION}")
        ver_lbl.add_css_class("version-pill")
        ver_lbl.set_halign(Gtk.Align.CENTER)
        card.append(ver_lbl)

        credit_lbl = Gtk.Label(label="Open-Source AI Companion · Apache License 2.0")
        credit_lbl.add_css_class("about-credit")
        card.append(credit_lbl)

        outer.append(card)
        return outer

    # ------------------------------------------------------------------
    # actions
    # ------------------------------------------------------------------
    def _open_settings(self):
        if self._settings_win is not None:
            self._settings_win.present()
            return
        fresh, _ = rkconfig.load()
        self.cfg.clear()
        self.cfg.update(fresh)
        win = SettingsWindow(self.cfg, on_save=self._on_settings_saved)
        win.set_application(self)
        win.connect("close-request", self._on_settings_closed)
        self._settings_win = win
        win.present()

    def _on_settings_closed(self, _win):
        self._settings_win = None
        return False

    def _run_wizard(self):
        wizard = WizardWindow(self, self.cfg, on_done=self._on_wizard_done)
        wizard.present()

    def _on_wizard_done(self, new_cfg: dict):
        self.cfg.clear()
        self.cfg.update(new_cfg)
        self.cfg.setdefault("app", {})["setup_complete"] = True
        rkconfig.save(self.cfg)
        self._send_ipc("reload")
        if self._status_subtitle:
            self._status_subtitle.set_text("Ready — say “Hey JARVIS”.")

    def _on_settings_saved(self, new_cfg: dict):
        old_app = dict(self.cfg.get("app") or {})
        new_app = dict(new_cfg.get("app") or {})
        old_orb = dict(self.cfg.get("orb") or {})
        new_orb = dict(new_cfg.get("orb") or {})
        orb_changed = (
            old_app.get("orb_enabled") != new_app.get("orb_enabled")
            or old_orb != new_orb
        )

        self.cfg.clear()
        self.cfg.update(new_cfg)
        if new_app.get("desktop_engine"):
            self._update_vision_engine_ui(str(new_app["desktop_engine"]))
        self._send_ipc("reload")
        self._refresh_opencode_sessions()

        if self._mute_btn:
            self._updating_mute = True
            speak = bool(new_cfg.get("voice", {}).get("speak", True))
            self._mute_btn.set_active(not speak)
            self._mute_btn.set_icon_name(
                "audio-volume-high-symbolic" if speak else "audio-volume-muted-symbolic"
            )
            self._updating_mute = False
        if orb_changed:
            if self.orb:
                try:
                    self.orb.shutdown()
                    self.orb.destroy()
                except Exception:
                    pass
                self.orb = None
            self._start_orb()

    def _start_orb(self):
        if not self.cfg.get("app", {}).get("orb_enabled", True):
            return
        try:
            from .orb import OrbWindow

            self.orb = OrbWindow(self, self.cfg)
            self.orb.present()
        except Exception as exc:
            print(f"[ui] orb unavailable: {exc}", file=sys.stderr)

    # ------------------------------------------------------------------
    # engine IPC (non-blocking)
    # ------------------------------------------------------------------
    def _send_ipc(self, cmd: str) -> None:
        self._send_ipc_payload({"cmd": cmd})

    def _send_ipc_payload(self, payload: dict) -> None:
        def worker():
            c = ClientConn(str(paths.socket_path()))
            if not c.connect(timeout=1.5):
                GLib.idle_add(self._apply_status, None)
                return
            try:
                c.request(payload, timeout=2.0)
            finally:
                c.close()

        threading.Thread(target=worker, daemon=True, name="ui-ipc-cmd").start()

    def _start_push_listener(self) -> None:
        threading.Thread(target=self._push_loop, daemon=True, name="ui-ipc-push").start()

    def _push_loop(self) -> None:
        while not self._poll_stop.is_set():
            conn = ClientConn(str(paths.socket_path()), on_push=self._on_push)
            if conn.connect(timeout=1.5):
                self._push_conn = conn
                while not self._poll_stop.is_set() and conn._sock is not None:
                    if not conn.send({"cmd": "ping"}):
                        break
                    self._poll_stop.wait(5.0)
                conn.close()
                self._push_conn = None
            self._poll_stop.wait(2.0)

    def _on_push(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "relay":
            GLib.idle_add(self._apply_relay, dict(msg))
        elif t == "session_selected" and msg.get("active"):
            GLib.idle_add(self._apply_active_session, dict(msg["active"]))
        elif t == "desktop_engine_changed" and msg.get("engine"):
            GLib.idle_add(self._update_vision_engine_ui, str(msg["engine"]))
        elif t == "error":
            err = str(msg.get("error") or "").strip()
            if err:
                GLib.idle_add(self._set_notice, f"Engine error: {err}")

    def _start_status_poll(self):
        threading.Thread(target=self._poll_loop, name="ui-status", daemon=True).start()

    def _poll_once(self) -> None:
        c = ClientConn(str(paths.socket_path()))
        if not c.connect(timeout=1.0):
            GLib.idle_add(self._apply_status, None)
            return
        try:
            msg = c.request({"cmd": "status"}, timeout=1.5)
        finally:
            c.close()
        GLib.idle_add(self._apply_status, msg)

    def _poll_loop(self):
        self._poll_once()
        while not self._poll_stop.wait(3.0):
            self._poll_once()

    def _apply_status(self, msg) -> bool:
        if not self._status_subtitle:
            return False
        if not msg or msg.get("type") != "status":
            if self._status_title:
                self._status_title.set_text("Engine Offline")
            self._status_subtitle.set_text("Click Start Engine to begin.")
            if self._status_dot:
                for cls in ("status-idle", "status-live", "status-error"):
                    self._status_dot.remove_css_class(cls)
                self._status_dot.add_css_class("status-error")
            if self._badge_label:
                self._badge_label.set_text("")
            if self._detail_label:
                self._detail_label.set_visible(False)
            if self._start_engine_btn:
                self._start_engine_btn.set_visible(True)
            return False

        if self._start_engine_btn:
            self._start_engine_btn.set_visible(False)

        raw_state = str(msg.get("state", "idle")).lower()
        state = raw_state.capitalize()
        online = "Online" if msg.get("online") else "Offline"
        wake = msg.get("wake", "off")
        live_on = bool(msg.get("live_mode", False))

        if self._status_title:
            if live_on:
                self._status_title.set_text("Live Talk Active")
            elif raw_state == "paused":
                self._status_title.set_text("Paused")
            else:
                self._status_title.set_text("Voice Ready")

        if self._status_dot:
            for cls in ("status-idle", "status-live", "status-error"):
                self._status_dot.remove_css_class(cls)
            if raw_state == "error":
                self._status_dot.add_css_class("status-error")
            elif live_on or raw_state in ("listening", "speaking"):
                self._status_dot.add_css_class("status-live")
            else:
                self._status_dot.add_css_class("status-idle")

        self._status_subtitle.set_text(f"{state} · {online} · Wake: {wake}")

        if self._live_btn is not None:
            self._updating_live = True
            self._live_btn.set_active(live_on)
            self._live_btn.set_label("Live Talk: ON" if live_on else "Live Talk")
            self._updating_live = False

        tts_info = msg.get("tts") or {}
        provider = tts_info.get("provider", "gemini")
        speak_on = bool(tts_info.get("speak", True))
        voice_en = tts_info.get("edge_voice_en", "")
        voice_ar = tts_info.get("edge_voice_ar", "")
        gem_voice = tts_info.get("gemini_voice", "Enceladus")
        fish_ok = bool(tts_info.get("fish_configured", False))
        if not speak_on:
            voice_label = "Muted"
        elif provider == "voicebox":
            vb_en = self.cfg.get("voice", {}).get("voicebox_voice_en", "Jarvis-George-EN")
            vb_ar = self.cfg.get("voice", {}).get("voicebox_voice_ar", "Gemini-Enceladus-AR")
            voice_label = f"Voicebox ({vb_en} / {vb_ar})"
        elif provider == "gemini":
            voice_label = f"Gemini ({gem_voice})"
        elif provider == "edge":
            voice_label = f"Edge ({voice_en} / {voice_ar})"
        elif provider == "fish":
            voice_label = "Fish Audio" if fish_ok else f"Gemini ({gem_voice})"
        else:
            voice_label = provider

        stt_prov = str(msg.get("stt_provider") or "groq").capitalize()
        if self._badge_label:
            self._badge_label.set_text(f"Voice: {voice_label}   ·   Mic: {stt_prov}")

        bits = [b for b in ((msg.get("text") or "").strip(), (msg.get("detail") or "").strip()) if b]
        if self._detail_label:
            self._detail_label.set_text(" — ".join(bits))
            self._detail_label.set_visible(bool(bits))

        if msg.get("desktop_engine"):
            self._update_vision_engine_ui(str(msg["desktop_engine"]))
        if msg.get("opencode_session"):
            self._apply_active_session(msg["opencode_session"])
        if msg.get("last_relay"):
            self._apply_relay(msg["last_relay"])

        if self._mute_btn:
            self._updating_mute = True
            self._mute_btn.set_active(not speak_on)
            self._mute_btn.set_icon_name(
                "audio-volume-high-symbolic" if speak_on else "audio-volume-muted-symbolic"
            )
            self._updating_mute = False
        return False


# ----------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("GSK_RENDERER", "cairo")
    os.environ.setdefault("VK_DRIVER_FILES", "/dev/null")
    os.environ.setdefault("VK_ICD_FILENAMES", "/dev/null")

    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="jarvis-rk-800-gui")
    ap.add_argument("--setup", action="store_true", help="open the first-launch wizard")
    ap.add_argument("--show", action="store_true", help="show the main window on launch")
    ap.add_argument(
        "--tab",
        choices=["hub", "skydive", "vision", "memory", "about"],
        default="hub",
        help="initial sidebar tab to open",
    )
    ap.add_argument("--skydive-pill", action="store_true", help="also open the floating Skydive pill")
    args, _unknown = ap.parse_known_args(argv)

    rkconfig.write_default_if_missing()
    cfg, warnings = rkconfig.load()
    for w in warnings:
        print(f"[config] {w}", file=sys.stderr)

    app = JarvisApp(
        cfg,
        open_setup=args.setup,
        force_show=args.show,
        initial_tab=args.tab,
        open_pill=args.skydive_pill,
    )
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
