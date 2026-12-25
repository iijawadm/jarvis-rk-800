"""Settings window — clean, dynamic GTK4/Adwaita PreferencesWindow bound to config.toml."""
from __future__ import annotations

import os
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from .. import config as rkconfig
from .. import paths
from ..engine import phone_caller, tts, vcursor_client
from ..engine.actions import desktop as desk
from ..engine.brains import opencode as oc_brain
from ..ipc import ClientConn


class SettingsWindow(Adw.PreferencesWindow):
    def __init__(self, cfg: dict, on_save):
        super().__init__(title="Jarvis RK 800 — Settings")
        self.set_default_size(700, 680)
        self.set_search_enabled(True)
        self.add_css_class("jarvis-window")
        self.add_css_class("fluid-settings")
        self.cfg = cfg
        self.on_save = on_save
        self._widgets: dict[tuple[str, str], tuple] = {}
        self._provider_rows: dict[str, list[Gtk.Widget]] = {}
        self._test_speaker: tts.Speaker | None = None
        self._testing_voice = False
        self._closed = False
        self._loading = True
        self._autosave_id = None

        raw_eng = str(cfg.get("app", {}).get("desktop_engine") or "tine").strip().lower()
        self._active_desktop_engine: str = raw_eng if raw_eng in ("tine", "deskdive") else "tine"
        self._updating_engine_ui = False
        self._engine_installing = False
        self._install_poll_id: int | None = None
        self._install_poll_inflight = False

        self._build()
        self._loading = False
        self._refresh_desktop_engines()
        self.connect("close-request", self._on_close)

    def _on_close(self, _win) -> bool:
        self._closed = True
        if self._install_poll_id is not None:
            try:
                GLib.source_remove(self._install_poll_id)
            except Exception:
                pass
            self._install_poll_id = None
        if self._autosave_id is not None:
            try:
                GLib.source_remove(self._autosave_id)
            except Exception:
                pass
            self._autosave_id = None
            self._save_now(show_toast=False)
        if self._test_speaker is not None:
            try:
                self._test_speaker.stop()
                self._test_speaker.cleanup()
            except Exception:
                pass
            self._test_speaker = None
        return False

    def _schedule_autosave(self) -> None:
        if self._loading or self._closed:
            return
        if self._autosave_id is not None:
            try:
                GLib.source_remove(self._autosave_id)
            except Exception:
                pass
        self._autosave_id = GLib.timeout_add(220, self._run_autosave)

    def _run_autosave(self) -> bool:
        self._autosave_id = None
        if not self._closed:
            self._save_now(show_toast=True)
        return False

    def _build(self) -> None:
        # ==============================================================
        # Page 1: Voice & Audio
        # ==============================================================
        voice_page = Adw.PreferencesPage(
            title="Voice", icon_name="audio-speakers-symbolic"
        )
        self.add(voice_page)

        tts_group = Adw.PreferencesGroup(
            title="Speech Output (TTS)",
            description="Gemini Enceladus with unlimited local Voicebox GPU backup and Edge/Piper fallback.",
        )
        voice_page.add(tts_group)

        self._add_switch(
            tts_group, "voice", "speak",
            "Speak replies", "Read Jarvis responses aloud on desktop speakers",
        )
        provider_row = self._add_combo(
            tts_group, "voice", "tts_provider", "Voice engine",
            "Active speech synthesis provider",
            [
                ("gemini", "Gemini Live TTS (Enceladus → Voicebox backup)"),
                ("voicebox", "Voicebox Local GPU (100% Free Unlimited)"),
                ("edge", "Edge Neural (Fast Cloud Stream)"),
                ("fish", "Fish Audio (API Key)"),
                ("piper", "Piper (Offline Fallback)"),
            ],
        )

        # Provider-specific rows — dynamically shown/hidden based on active engine!
        gem_row = self._add_combo(
            tts_group, "voice", "gemini_voice", "Gemini voice",
            "Studio voice used for both Arabic and English",
            [
                ("Enceladus", "Enceladus — Warm & Intimate"),
                ("Puck", "Puck — Upbeat & Energetic"),
                ("Charon", "Charon — Deep & Calm"),
                ("Fenrir", "Fenrir — Dynamic & Warm"),
                ("Orus", "Orus — Firm Studio"),
                ("Aoede", "Aoede — Natural Female"),
                ("Kore", "Kore — Bright Female"),
                ("Zephyr", "Zephyr — Conversational"),
            ],
        )
        vb_en_row = self._add_combo(
            tts_group, "voice", "voicebox_voice_en", "Voicebox English voice",
            "Local GPU voice profile for English",
            [
                ("Jarvis-George-EN", "Jarvis-George (British Jarvis)"),
                ("Daniel-EN", "Daniel (British Broadcaster)"),
                ("Puck-EN", "Puck (Upbeat)"),
                ("Michael-EN", "Michael (Deep Warm)"),
                ("Heart-EN", "Heart (Expressive Female)"),
            ],
        )
        vb_ar_row = self._add_combo(
            tts_group, "voice", "voicebox_voice_ar", "Voicebox Arabic voice",
            "Local GPU voice profile for Arabic",
            [
                ("Gemini-Enceladus-AR", "Gemini-Enceladus-AR (Enceladus Clone)"),
                ("Gemini-Puck-AR", "Gemini-Puck-AR (Puck Clone)"),
                ("Brian-Studio-AR", "Brian-Studio-AR (Deep Studio)"),
                ("Shakir-Lively-AR", "Shakir-Lively-AR (Lively)"),
                ("Jarvis-George-AR", "Jarvis-George-AR (Classic Jarvis)"),
                ("Michael-Deep-AR", "Michael-Deep-AR (Documentary)"),
                ("Heart-Female-AR", "Heart-Female-AR (Female)"),
            ],
        )
        edge_en_row = self._add_combo(
            tts_group, "voice", "edge_voice_en", "Edge English voice",
            "Fast neural English voice",
            tts.EDGE_VOICES_EN,
        )
        edge_ar_row = self._add_combo(
            tts_group, "voice", "edge_voice_ar", "Edge Arabic voice",
            "Fast neural Arabic voice",
            tts.EDGE_VOICES_AR,
        )

        # Fish Audio controls (shown only when Fish provider selected)
        fish_key_cur = tts.Speaker(self.cfg)._fish_api_key()
        fish_row = Adw.PasswordEntryRow(title="Fish Audio API Key")
        if fish_key_cur:
            fish_row.set_text(fish_key_cur)
        self._fish_key_entry = fish_row
        tts_group.add(fish_row)
        fish_en_row = self._add_combo(
            tts_group, "voice", "fish_voice_en", "Fish English voice",
            "Deep Jarvis-style English voice on Fish Audio (s2.1-pro-free)",
            tts.FISH_VOICES_EN,
        )
        fish_ar_row = self._add_combo(
            tts_group, "voice", "fish_voice_ar", "Fish Arabic voice",
            "Deep cinematic Arabic voice on Fish Audio (s2.1-pro-free)",
            tts.FISH_VOICES_AR,
        )
        fish_speed_row = self._add_scale(
            tts_group, "voice", "fish_speed", "Fish speaking speed", 0.75, 1.25, 0.05
        )

        self._provider_rows = {
            "gemini": [gem_row, vb_ar_row],
            "voicebox": [vb_en_row, vb_ar_row],
            "edge": [edge_en_row, edge_ar_row],
            "fish": [fish_row, fish_en_row, fish_ar_row, fish_speed_row],
            "piper": [],
        }
        provider_row.connect("notify::selected", lambda *_: self._sync_provider_visibility())
        self._sync_provider_visibility()

        self._add_switch(
            tts_group, "voice", "arabic_tts_enabled",
            "Speak Arabic replies",
            "Disable to keep spoken replies English-only",
        )
        self._add_scale(tts_group, "voice", "volume", "Output volume", 0.0, 1.5, 0.05)

        # Voice Preview Row (with live status + Stop button + race-free lock)
        self._preview_row = Adw.ActionRow(
            title="Test active voice",
            subtitle="Plays a live sample using your currently selected engine and voice",
        )
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        self._btn_test_ar = Gtk.Button(label="Test AR")
        self._btn_test_ar.add_css_class("suggested-action")
        self._btn_test_ar.add_css_class("glass-pill")
        self._btn_test_ar.add_css_class("glass-pill-sm")
        self._btn_test_ar.connect("clicked", lambda *_: self._test_voice("ar"))
        self._btn_test_en = Gtk.Button(label="Test EN")
        self._btn_test_en.add_css_class("glass-pill")
        self._btn_test_en.add_css_class("glass-pill-sm")
        self._btn_test_en.connect("clicked", lambda *_: self._test_voice("en"))
        self._btn_test_stop = Gtk.Button(icon_name="media-playback-stop-symbolic")
        self._btn_test_stop.add_css_class("circular")
        self._btn_test_stop.add_css_class("glass-icon-btn")
        self._btn_test_stop.set_tooltip_text("Stop preview")
        self._btn_test_stop.set_sensitive(False)
        self._btn_test_stop.connect("clicked", lambda *_: self._stop_test_voice())
        btn_box.append(self._btn_test_ar)
        btn_box.append(self._btn_test_en)
        btn_box.append(self._btn_test_stop)
        self._preview_row.add_suffix(btn_box)
        tts_group.add(self._preview_row)

        # Speech Recognition (STT)
        stt_group = Adw.PreferencesGroup(
            title="Speech Recognition (STT)",
            description="Arabic + English transcription accuracy and live listening controls.",
        )
        voice_page.add(stt_group)
        self._add_combo(
            stt_group, "voice", "stt_provider", "STT engine",
            "Primary transcription engine",
            [
                ("groq", "Groq Whisper Large-v3 (Free Fast — Best AR + EN)"),
                ("gemini", "Gemini Native Audio (Free Bilingual)"),
                ("local", "Local faster-whisper (Offline CPU)"),
            ],
        )
        self._add_switch(
            stt_group, "voice", "live_conversation",
            "Live Talk mode", "Keep listening continuously after each reply",
        )
        self._add_combo(
            stt_group, "voice", "default_language", "Default language",
            "Fallback language when auto-detect is uncertain",
            [("ar", "Arabic (العربية)"), ("en", "English")],
        )
        self._add_switch(
            stt_group, "voice", "auto_detect",
            "Auto-detect language", "Switch automatically between Arabic and English",
        )
        self._add_switch(
            stt_group, "voice", "ack_enabled",
            "Wake sound chime", "Play a brief cue when Jarvis starts listening",
        )
        self._add_combo(
            stt_group, "voice", "stt_model", "Offline Whisper model",
            "Used only when local STT or offline fallback runs",
            [
                ("base", "Base (fastest)"),
                ("small", "Small (balanced)"),
                ("medium", "Medium (most accurate)"),
            ],
        )
        self._add_scale(stt_group, "voice", "listen_timeout", "Max speech length (s)", 10.0, 180.0, 5.0)

        omni_hint = Adw.ActionRow(
            title="Local Qwen2.5-Omni-3B (Arabic Audio + Vision)",
            subtitle="Direct Arabic voice understanding &amp; Start/Stop controls live under the Brain tab",
        )
        omni_jump_btn = Gtk.Button(label="Open Brain Tab", valign=Gtk.Align.CENTER)
        omni_jump_btn.add_css_class("glass-pill")
        omni_jump_btn.add_css_class("glass-pill-sm")
        omni_jump_btn.connect("clicked", lambda *_: hasattr(self, "_brain_page") and self.set_visible_page(self._brain_page))
        omni_hint.add_suffix(omni_jump_btn)
        stt_group.add(omni_hint)

        duplex_group = Adw.PreferencesGroup(
            title="Full-Duplex Live Talk",
            description="Echo cancellation and instant voice interruption.",
        )
        voice_page.add(duplex_group)
        self._add_switch(
            duplex_group, "voice", "aec_enabled",
            "PipeWire Echo Cancellation",
            "Prevents Jarvis from hearing its own speaker output",
        )
        self._add_switch(
            duplex_group, "voice", "duplex_barge_in",
            "Instant barge-in",
            "Start speaking anytime to interrupt Jarvis mid-sentence",
        )
        self._add_switch(
            duplex_group, "voice", "duplex_jarvis_interject",
            "Proactive interjections",
            "Allow Jarvis to chime in on clear commands",
        )
        self._add_spin(duplex_group, "voice", "live_silence_ms", "Turn silence pause (ms)", 250, 1500, 50)

        wake_group = Adw.PreferencesGroup(title="Wake Words")
        voice_page.add(wake_group)
        self._add_switch(wake_group, "wake", "enabled", "Wake word detection", 'Listen for "Hey JARVIS" / "OK JARVIS"')
        self._add_switch(wake_group, "wake", "hey_jarvis", "Hey JARVIS", "openWakeWord neural detector")
        self._add_switch(wake_group, "wake", "ok_jarvis", "OK JARVIS", "Vosk grammar detector")
        self._add_scale(wake_group, "wake", "sensitivity", "Wake sensitivity", 0.1, 0.95, 0.05)
        self._add_switch(wake_group, "wake", "push_to_talk", "Push-to-talk", "Click orb to start talking")

        # ==============================================================
        # Page 2: Controls & Phone (Desktop Engine, Virtual Cursor, Phone)
        # ==============================================================
        ctrl_page = Adw.PreferencesPage(
            title="Controls", icon_name="input-mouse-symbolic"
        )
        self.add(ctrl_page)

        # --- Desktop Control Engine Card (Tine vs DeskDive) -----------
        engine_group = Adw.PreferencesGroup(
            title="Desktop Control Engine",
            description="Switch between Tine (zero-popup Wayland) and DeskDive (MCP ScreenCast). Syncs live with Jarvis &amp; OpenCode.",
        )
        ctrl_page.add(engine_group)

        switcher_row = Adw.PreferencesRow(activatable=False, selectable=False)
        switcher_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        switcher_box.add_css_class("engine-switcher-card")

        switcher_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        switcher_title = Gtk.Label(label="Active Desktop Engine", xalign=0)
        switcher_title.add_css_class("engine-card-title")
        switcher_title.set_hexpand(True)
        switcher_head.append(switcher_title)

        self._engine_active_pill = Gtk.Label(label="", xalign=0.5)
        self._engine_active_pill.add_css_class("engine-pill-active")
        self._engine_active_pill.set_valign(Gtk.Align.CENTER)
        switcher_head.append(self._engine_active_pill)
        switcher_box.append(switcher_head)

        seg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        seg_box.set_homogeneous(True)
        seg_box.add_css_class("engine-segmented")

        self._btn_eng_tine = Gtk.ToggleButton(label="Tine · Zero-Popup Wayland")
        self._btn_eng_tine.add_css_class("flat")
        self._btn_eng_tine.add_css_class("engine-seg-btn")
        self._btn_eng_tine.connect("toggled", self._on_engine_toggle_clicked, "tine")
        seg_box.append(self._btn_eng_tine)

        self._btn_eng_deskdive = Gtk.ToggleButton(label="DeskDive · MCP ScreenCast")
        self._btn_eng_deskdive.add_css_class("flat")
        self._btn_eng_deskdive.add_css_class("engine-seg-btn")
        self._btn_eng_deskdive.connect("toggled", self._on_engine_toggle_clicked, "deskdive")
        seg_box.append(self._btn_eng_deskdive)

        switcher_box.append(seg_box)
        switcher_row.set_child(switcher_box)
        engine_group.add(switcher_row)
        self._apply_engine_switcher_ui(self._active_desktop_engine)

        # Tine runtime status + 1-click installer row
        self._tine_row = Adw.ActionRow(
            title="Tine",
            subtitle="Checking Wayland + Visual Cursor runtime…",
        )
        tine_suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
        self._tine_badge = Gtk.Label(label="Checking", valign=Gtk.Align.CENTER)
        self._tine_badge.add_css_class("engine-badge")
        tine_suffix.append(self._tine_badge)
        self._btn_install_tine = Gtk.Button(label="Install / Repair Tine", valign=Gtk.Align.CENTER)
        self._btn_install_tine.add_css_class("glass-pill")
        self._btn_install_tine.add_css_class("glass-pill-sm")
        self._btn_install_tine.connect("clicked", lambda *_: self._start_engine_install("tine"))
        tine_suffix.append(self._btn_install_tine)
        self._tine_row.add_suffix(tine_suffix)
        engine_group.add(self._tine_row)

        # DeskDive runtime status + 1-click installer row
        self._deskdive_row = Adw.ActionRow(
            title="DeskDive",
            subtitle="Checking MCP ScreenCast runtime…",
        )
        dd_suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
        self._deskdive_badge = Gtk.Label(label="Checking", valign=Gtk.Align.CENTER)
        self._deskdive_badge.add_css_class("engine-badge")
        dd_suffix.append(self._deskdive_badge)
        self._btn_install_deskdive = Gtk.Button(label="Install / Repair DeskDive", valign=Gtk.Align.CENTER)
        self._btn_install_deskdive.add_css_class("glass-pill")
        self._btn_install_deskdive.add_css_class("glass-pill-sm")
        self._btn_install_deskdive.connect("clicked", lambda *_: self._start_engine_install("deskdive"))
        dd_suffix.append(self._btn_install_deskdive)
        self._deskdive_row.add_suffix(dd_suffix)
        engine_group.add(self._deskdive_row)

        # 1-Click Install Both + live spinner & progress text
        self._engine_install_row = Adw.ActionRow(
            title="One-Click Engine Setup",
            subtitle="Install or repair both engines in the background without restarting Jarvis",
        )
        inst_suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
        self._engine_spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        self._engine_spinner.set_visible(False)
        inst_suffix.append(self._engine_spinner)

        self._btn_refresh_engines = Gtk.Button(
            icon_name="view-refresh-symbolic",
            valign=Gtk.Align.CENTER,
        )
        self._btn_refresh_engines.set_tooltip_text("Refresh engine status")
        self._btn_refresh_engines.add_css_class("circular")
        self._btn_refresh_engines.add_css_class("glass-icon-btn")
        self._btn_refresh_engines.connect("clicked", lambda *_: self._refresh_desktop_engines(show_toast=True))
        inst_suffix.append(self._btn_refresh_engines)

        self._btn_install_both = Gtk.Button(label="Install Both", valign=Gtk.Align.CENTER)
        self._btn_install_both.add_css_class("suggested-action")
        self._btn_install_both.add_css_class("glass-pill")
        self._btn_install_both.add_css_class("glass-pill-sm")
        self._btn_install_both.connect("clicked", lambda *_: self._start_engine_install("both"))
        inst_suffix.append(self._btn_install_both)

        self._engine_install_row.add_suffix(inst_suffix)
        engine_group.add(self._engine_install_row)

        from ..engine.deskdive_bridge import DESKDIVE_BIN
        px, py, pw, ph, tw, th = desk.display_layout()
        uinput_ok = os.path.exists("/dev/uinput") and os.access("/dev/uinput", os.R_OK | os.W_OK)
        vcursor_ok = vcursor_client.socket_path().exists()
        deskdive_ok = DESKDIVE_BIN.is_file()
        token_ok = (paths.Path.home() / ".local/state/jarvis-rk-800/screencast_token.json").is_file()

        mouse_group = Adw.PreferencesGroup(
            title="Live Capture &amp; Virtual AI Cursor",
            description="Test screen capture &amp; /dev/uinput pointer synced live with the holographic Virtual AI Cursor.",
        )
        ctrl_page.add(mouse_group)

        self._dd_status_row = Adw.ActionRow(
            title="Wayland Capture Diagnostics",
            subtitle=(
                f"Ready · {pw}×{ph} · /dev/uinput {'OK' if uinput_ok else 'Missing'} · ScreenCast {'Authorized' if token_ok else 'Pending'}"
                if deskdive_ok else f"Display {pw}×{ph} · /dev/uinput {'OK' if uinput_ok else 'Missing'}"
            ),
        )
        btn_dd_test = Gtk.Button(label="Test Capture", valign=Gtk.Align.CENTER)
        btn_dd_test.add_css_class("glass-pill")
        btn_dd_test.add_css_class("glass-pill-sm")
        btn_dd_test.connect("clicked", lambda *_: self._test_deskdive())
        self._dd_status_row.add_suffix(btn_dd_test)
        mouse_group.add(self._dd_status_row)

        self._vcursor_row = Adw.ActionRow(
            title="Holographic Virtual AI Cursor",
            subtitle="Active — shows visible glowing pointer &amp; click ripples on every AI action"
            if vcursor_ok else "Offline — click Start Cursor to show AI clicks visually",
        )
        vc_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        btn_vc_start = Gtk.Button(label="Restart Cursor" if vcursor_ok else "Start Cursor")
        btn_vc_start.add_css_class("glass-pill")
        btn_vc_start.add_css_class("glass-pill-sm")
        btn_vc_start.connect("clicked", lambda *_: self._restart_vcursor())
        btn_mouse_test = Gtk.Button(label="Preview")
        btn_mouse_test.add_css_class("suggested-action")
        btn_mouse_test.add_css_class("glass-pill")
        btn_mouse_test.add_css_class("glass-pill-sm")
        btn_mouse_test.connect("clicked", lambda *_: self._preview_mouse())
        vc_box.append(btn_vc_start)
        vc_box.append(btn_mouse_test)
        btn_vc_hide = Gtk.Button(label="Hide Now")
        btn_vc_hide.add_css_class("glass-pill")
        btn_vc_hide.add_css_class("glass-pill-sm")
        btn_vc_hide.connect("clicked", lambda *_: self._hide_vcursor_now())
        vc_box.append(btn_vc_hide)
        self._vcursor_row.add_suffix(vc_box)
        mouse_group.add(self._vcursor_row)

        self._add_spin(
            mouse_group, "vcursor", "auto_hide_seconds",
            "Auto-hide AI cursor after idle (seconds)",
            0, 3600, 30,
        )
        vc_preset_row = Adw.ActionRow(
            title="Quick cursor hide timer",
            subtitle="Choose how long Jarvis / Tine cursor stays idle before hiding (default 5 min · 0 = never)",
        )
        preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        for lbl, secs in (("30s", 30), ("1m", 60), ("5m", 300), ("10m", 600), ("Never", 0)):
            pb = Gtk.Button(label=lbl)
            pb.add_css_class("glass-pill")
            pb.add_css_class("glass-pill-sm")
            pb.connect("clicked", lambda _b, s=secs: self._set_vcursor_idle(s))
            preset_box.append(pb)
        vc_preset_row.add_suffix(preset_box)
        mouse_group.add(vc_preset_row)

        phone_group = Adw.PreferencesGroup(
            title="Android Phone &amp; Cloudflare Tunnel",
            description="Live HTTPS Cloudflare tunnel bridging your Android Jarvis app and your active OpenCode session.",
        )
        ctrl_page.add(phone_group)
        phone_active = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "jarvis-phone.service"],
            check=False,
        ).returncode == 0
        live_url = phone_caller.get_live_phone_url(incoming=False).split("?")[0]
        self._phone_tunnel_row = Adw.ActionRow(
            title="Cloudflare HTTPS Tunnel",
            subtitle=f"{'Online' if phone_active else 'Offline'} · {live_url}",
        )
        btn_tunnel = Gtk.Button(
            label="Restart Tunnel" if phone_active else "Start Tunnel",
            valign=Gtk.Align.CENTER,
        )
        btn_tunnel.add_css_class("suggested-action")
        btn_tunnel.add_css_class("glass-pill")
        btn_tunnel.add_css_class("glass-pill-sm")
        btn_tunnel.connect("clicked", lambda *_: self._restart_phone_tunnel())
        self._phone_tunnel_row.add_suffix(btn_tunnel)
        phone_group.add(self._phone_tunnel_row)

        ring_row = Adw.ActionRow(
            title="Call my phone",
            subtitle="Push a native ringtone to your Android app immediately or after 15 seconds",
        )
        ring_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        btn_ring_now = Gtk.Button(label="Ring Now")
        btn_ring_now.add_css_class("suggested-action")
        btn_ring_now.add_css_class("glass-pill")
        btn_ring_now.add_css_class("glass-pill-sm")
        btn_ring_now.connect("clicked", lambda *_: self._trigger_phone_call(0))
        btn_ring_15 = Gtk.Button(label="Ring in 15s")
        btn_ring_15.add_css_class("glass-pill")
        btn_ring_15.add_css_class("glass-pill-sm")
        btn_ring_15.connect("clicked", lambda *_: self._trigger_phone_call(15))
        ring_box.append(btn_ring_now)
        ring_box.append(btn_ring_15)
        ring_row.add_suffix(ring_box)
        phone_group.add(ring_row)

        tray_group = Adw.PreferencesGroup(title="System Tray &amp; Services")
        ctrl_page.add(tray_group)
        tray_row = Adw.ActionRow(
            title="GNOME System Tray Icon",
            subtitle="Quick access to Voice, Open Window, and Instant Quit",
        )
        btn_tray = Gtk.Button(label="Ensure Tray Active", valign=Gtk.Align.CENTER)
        btn_tray.add_css_class("glass-pill")
        btn_tray.add_css_class("glass-pill-sm")
        btn_tray.connect("clicked", lambda *_: self._ensure_tray())
        tray_row.add_suffix(btn_tray)
        tray_group.add(tray_row)

        # ==============================================================
        # Page 3: Brain & Local Model
        # ==============================================================
        brain_page = Adw.PreferencesPage(
            title="Brain", icon_name="network-server-symbolic"
        )
        self._brain_page = brain_page
        self.add(brain_page)

        brain_group = Adw.PreferencesGroup(
            title="Voice Relay &amp; OpenCode Sync",
            description="Instant voice relay synced live to whichever OpenCode session you have open.",
        )
        brain_page.add(brain_group)
        self._add_switch(
            brain_group, "brain", "opencode_follow_active",
            "Auto-follow active OpenCode session",
            "Off = isolated JARVIS RK 800 session (recommended) · On = sync with whichever tab is open in OpenCode",
        )
        self._add_switch(
            brain_group, "brain", "mediator_enabled",
            "Smart voice triage",
            "Reply directly to greetings &amp; casual chat in &lt;1 s; delegate to OpenCode only on real tasks",
        )
        self._add_switch(
            brain_group, "brain", "zero_thinking",
            "Fast response mode",
            "Skip internal reasoning delays for instant responses",
        )
        self._add_combo(
            brain_group, "brain", "opencode_agent", "OpenCode execution agent",
            "Jarvis uses your active Desktop Control Engine (Tine or DeskDive); Build has all tools",
            [
                ("jarvis", "Jarvis (Active Desktop Engine — Recommended)"),
                ("build", "Build (Full Tools)"),
                ("plan", "Plan (Read-Only)"),
            ],
        )
        self._add_combo(
            brain_group, "brain", "primary", "Primary brain",
            "Default AI model used for OpenCode execution",
            [
                ("mimo", "OpenCode Fast Pool (Zero-Thinking Free)"),
                ("free_llm", "Free-LLM Router (auto:fast)"),
                ("omni", "Local Qwen2.5-Omni-3B (Arabic Audio + Vision)"),
                ("local", "Local Ollama (Offline, think=false)"),
            ],
        )
        self._add_switch(brain_group, "brain", "online_enabled", "Enable online providers", "Allow OpenCode and Free LLM requests")
        self._add_switch(brain_group, "brain", "auto_router_enabled", "Free LLM Auto Router", "Automatic fast fallback router")
        self._add_switch(brain_group, "brain", "fallback_enabled", "Automatic fallback", "Switch to next provider on failure")
        self._add_switch(brain_group, "brain", "memory_context_enabled", "Inject master memory", "Include identity and standing rules in prompts")
        self._add_spin(brain_group, "brain", "history_turns", "Remembered turns", 0, 50, 1)
        self._add_spin(brain_group, "brain", "max_reply_sentences", "Max spoken sentences", 1, 6, 1)
        self._add_combo(
            brain_group, "brain", "image_provider", "Image generation backend",
            "Provider used when asked to generate an image",
            [
                ("auto", "Auto (Online Flux → Local SD-Turbo)"),
                ("online", "Online only (Pollinations Flux)"),
                ("local", "Local only (SD-Turbo)"),
            ],
        )

        local_group = Adw.PreferencesGroup(title="Local Model (Ollama)")
        brain_page.add(local_group)
        self._add_entry(local_group, "local", "model", "Model name")
        self._add_switch(
            local_group, "local", "tools_enabled",
            "Native tool calling",
            "Allow local models to open apps, control Vivaldi, and inspect files",
        )
        self._add_entry(local_group, "local", "url", "Ollama URL")
        self._add_combo(
            local_group, "local", "device", "Compute device",
            "Where local models execute",
            [("gpu", "GPU (pinned VRAM)"), ("cpu", "CPU only")],
        )
        self._add_spin(local_group, "local", "num_ctx", "Context window", 1024, 32768, 256)
        self._add_spin(local_group, "local", "timeout", "Request timeout (s)", 10, 300, 1)

        # Local Omni Brain (Qwen2.5-Omni-3B GGUF — CUDA 12.8 on-demand)
        omni_group = Adw.PreferencesGroup(
            title="Local Omni Brain (Qwen2.5-Omni-3B · 3.4 GB)",
            description="Native Arabic &amp; English audio + vision + text input on GTX 1660 Ti (on-demand — 0 MiB VRAM when stopped).",
        )
        brain_page.add(omni_group)
        self._omni_status_row = Adw.ActionRow(
            title="Omni 3B server",
            subtitle="Checking status…",
        )
        self._omni_test_btn = Gtk.Button(label="Test Arabic", valign=Gtk.Align.CENTER)
        self._omni_test_btn.add_css_class("glass-pill")
        self._omni_test_btn.add_css_class("glass-pill-sm")
        self._omni_test_btn.connect("clicked", self._on_omni_test)
        self._omni_status_row.add_suffix(self._omni_test_btn)

        self._omni_toggle_btn = Gtk.Button(label="Start", valign=Gtk.Align.CENTER)
        self._omni_toggle_btn.add_css_class("suggested-action")
        self._omni_toggle_btn.add_css_class("glass-pill")
        self._omni_toggle_btn.add_css_class("glass-pill-sm")
        self._omni_toggle_btn.connect("clicked", self._on_omni_toggle)
        self._omni_status_row.add_suffix(self._omni_toggle_btn)
        omni_group.add(self._omni_status_row)
        self._refresh_omni_status()

        # Laya System-1 Decision Engine
        laya_group = Adw.PreferencesGroup(
            title="Laya Decision Engine (System-1)",
            description="Non-autoregressive multilingual router, brain-tier picker &amp; high-risk safety gate (Apache-2.0).",
        )
        brain_page.add(laya_group)
        self._add_switch(
            laya_group, "decision", "enabled",
            "Enable Laya decision model",
            "Classify intent, brain tier, and destructive risk before LLM execution",
        )
        self._add_combo(
            laya_group, "decision", "engine", "Decision backend",
            "Laya ModernBERT neural classifier or instant regex heuristic",
            [
                ("laya", "Laya Multilingual (System-1 Neural)"),
                ("heuristic", "Heuristic Fallback (0 ms)"),
                ("off", "Off"),
            ],
        )
        self._add_combo(
            laya_group, "decision", "device", "Compute device",
            "Auto uses CUDA only when >= 1.8 GB VRAM is free to avoid OOM",
            [("auto", "Auto (VRAM-safe)"), ("cpu", "CPU"), ("cuda", "CUDA GPU")],
        )
        self._add_scale(laya_group, "decision", "confidence_threshold", "Route confidence threshold", 0.2, 0.95, 0.05)
        self._add_scale(laya_group, "decision", "risk_threshold", "Safety confirmation threshold", 0.2, 0.95, 0.05)
        self._laya_status_row = Adw.ActionRow(
            title="Laya live status",
            subtitle="Checking status…",
        )
        laya_test_btn = Gtk.Button(label="Test Laya", valign=Gtk.Align.CENTER)
        laya_test_btn.add_css_class("glass-pill")
        laya_test_btn.add_css_class("glass-pill-sm")
        laya_test_btn.connect("clicked", self._on_test_laya)
        self._laya_status_row.add_suffix(laya_test_btn)
        laya_group.add(self._laya_status_row)
        self._refresh_laya_status()

        # ==============================================================
        # Page 4: Appearance & Privacy
        # ==============================================================
        general_page = Adw.PreferencesPage(
            title="General", icon_name="preferences-system-symbolic"
        )
        self.add(general_page)

        gen_group = Adw.PreferencesGroup(title="Application &amp; Floating Widget")
        general_page.add(gen_group)
        self._add_switch(gen_group, "app", "orb_enabled", "Floating widget", "Show the floating Jarvis face or orb on desktop")
        self._add_combo(
            gen_group, "orb", "style", "Floating style",
            "Switch between the expressive robot face and a sleek circular Liquid Glass orb",
            [("face", "Robot Face (EMO Eyes)"), ("orb", "Liquid Glass Orb (Circle)")],
        )
        self._add_switch(gen_group, "orb", "always_on_top", "Always on top", "Keep the floating widget above other windows")
        self._add_switch(
            gen_group, "orb", "always_on_visible_workspace", "Always on visible workspace",
            "Pin across all GNOME workspaces (off = freely move between desktops)",
        )
        self._add_switch(gen_group, "app", "close_hides_window", "Close hides to tray", "Keep Jarvis running when window closes (off = Quit All)")
        self._add_combo(
            gen_group, "app", "language_ui", "Interface language",
            "Preferred UI language",
            [("en", "English"), ("ar", "Arabic (العربية)")],
        )
        self._add_spin(gen_group, "orb", "size", "Widget size (px)", 72, 320, 1)
        self._add_scale(gen_group, "orb", "opacity", "Widget opacity", 0.3, 1.0, 0.05)
        self._add_combo(
            gen_group, "orb", "palette", "Color theme",
            "Visual accent color of the floating widget",
            [("cyan", "Arctic Cyan"), ("teal", "Signal Teal"), ("amber", "Studio Amber"), ("mono", "Monochrome")],
        )
        self._add_switch(gen_group, "orb", "show_transcript", "DeskDive thought cloud", "Show speech cloud above widget when DeskDive is active")
        self._add_switch(gen_group, "orb", "click_through", "Click-through", "Let mouse clicks pass straight through")
        self._add_switch(gen_group, "orb", "reduced_motion", "Reduced motion", "Disable pulse rings and smooth animations")

        priv_group = Adw.PreferencesGroup(title="Privacy &amp; Safety")
        general_page.add(priv_group)
        self._add_switch(priv_group, "privacy", "save_conversations", "Save conversations locally", "SQLite history for follow-up context")
        self._add_switch(priv_group, "privacy", "screen_on_demand_only", "Screen capture on demand", "Only inspect screen when requested")
        self._add_switch(priv_group, "privacy", "screenshots_to_online", "Share screenshots with online AI", "Only when explicitly asked")
        self._add_switch(priv_group, "safety", "confirm_high_risk", "Confirm high-risk actions", "Prompt before shutdown, reboot, or Wi-Fi toggle")
        self._add_switch(priv_group, "integrations", "adb", "ADB Android integration", "Allow ADB device commands")

        wiz_row = Adw.ActionRow(
            title="Setup Wizard",
            subtitle="Re-run the interactive first-launch wizard (Identity, Brain, Laya, Voice, Obsidian Mind)",
        )
        wiz_btn = Gtk.Button(label="Run Setup Wizard", valign=Gtk.Align.CENTER)
        wiz_btn.add_css_class("glass-pill")
        wiz_btn.add_css_class("glass-pill-sm")
        wiz_btn.connect("clicked", self._on_run_wizard)
        wiz_row.add_suffix(wiz_btn)
        wiz_row.set_activatable_widget(wiz_btn)
        priv_group.add(wiz_row)

        # Clean Save & Apply footer on each page
        for page in (voice_page, ctrl_page, brain_page, general_page):
            actions = Adw.PreferencesGroup()
            save_row = Adw.ActionRow(
                title="Save &amp; Apply Changes",
                subtitle="Updates config.toml and reloads Jarvis live without restarting",
            )
            save_btn = Gtk.Button(label="Save & Apply", valign=Gtk.Align.CENTER)
            save_btn.add_css_class("suggested-action")
            save_btn.add_css_class("glass-pill")
            save_btn.add_css_class("glass-pill-sm")
            save_btn.connect("clicked", self._on_save)
            save_row.add_suffix(save_btn)
            save_row.set_activatable_widget(save_btn)
            actions.add(save_row)
            page.add(actions)

    # -------------------------------------------------------------------
    # dynamic visibility & native Adwaita row helpers
    # -------------------------------------------------------------------
    def _sync_provider_visibility(self) -> None:
        entry = self._widgets.get(("voice", "tts_provider"))
        if not entry:
            return
        row, values = entry[1], entry[2]
        idx = row.get_selected()
        active = values[idx] if idx < len(values) else "gemini"
        visible_set = set(self._provider_rows.get(active, []))
        all_rows = {r for rows in self._provider_rows.values() for r in rows}
        for r in all_rows:
            r.set_visible(r in visible_set)

    def _val(self, section: str, key: str, default=None):
        return self.cfg.get(section, {}).get(key, default)

    def _add_switch(self, group, section, key, title, subtitle):
        row = Adw.SwitchRow(
            title=title,
            subtitle=subtitle,
            active=bool(self._val(section, key, False)),
        )
        row.connect("notify::active", lambda *_: self._schedule_autosave())
        group.add(row)
        self._widgets[(section, key)] = ("switch", row)
        return row

    def _add_spin(self, group, section, key, title, min_v, max_v, step):
        cur = float(self._val(section, key, min_v))
        adj = Gtk.Adjustment(value=cur, lower=min_v, upper=max_v, step_increment=step)
        row = Adw.SpinRow(
            title=title,
            adjustment=adj,
            climb_rate=step,
            digits=0 if step >= 1 else 2,
        )
        row.connect("notify::value", lambda *_: self._schedule_autosave())
        group.add(row)
        self._widgets[(section, key)] = ("spin", row)
        return row

    def _add_scale(self, group, section, key, title, min_v, max_v, step):
        row = Adw.ActionRow(title=title)
        cur = float(self._val(section, key, min_v))
        adj = Gtk.Adjustment(value=cur, lower=min_v, upper=max_v, step_increment=step)
        scale = Gtk.Scale(
            adjustment=adj, draw_value=True, digits=2 if step < 1 else 0,
            valign=Gtk.Align.CENTER,
        )
        scale.set_size_request(210, -1)
        scale.connect("value-changed", lambda *_: self._schedule_autosave())
        row.add_suffix(scale)
        group.add(row)
        self._widgets[(section, key)] = ("scale", scale)
        return row

    def _add_combo(self, group, section, key, title, subtitle, options):
        store = Gtk.StringList()
        for _val, label in options:
            store.append(label)
        row = Adw.ComboRow(title=title, subtitle=subtitle, model=store)
        row.add_css_class("jarvis-combo-row")
        chevron_wrap = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        chevron_wrap.add_css_class("combo-chevron-badge")
        chevron_wrap.set_can_target(False)
        chevron = Gtk.Image.new_from_icon_name("go-down-symbolic")
        chevron.set_pixel_size(13)
        chevron.set_can_target(False)
        chevron_wrap.append(chevron)
        row.add_suffix(chevron_wrap)
        cur = self._val(section, key)
        for i, (val, _) in enumerate(options):
            if val == cur:
                row.set_selected(i)
                break
        row.connect("notify::selected", lambda *_: self._schedule_autosave())
        group.add(row)
        self._widgets[(section, key)] = ("combo", row, [v for v, _ in options])
        return row

    def _add_entry(self, group, section, key, title):
        row = Adw.EntryRow(title=title)
        row.set_text(str(self._val(section, key, "")))
        row.connect("apply", lambda *_: self._schedule_autosave())
        row.connect("changed", lambda *_: self._schedule_autosave())
        group.add(row)
        self._widgets[(section, key)] = ("entry", row)
        return row

    # -------------------------------------------------------------------
    # interactive tests & save
    # -------------------------------------------------------------------
    def _collect_cfg(self) -> dict:
        new_cfg = rkconfig.load()[0]
        for (section, key), (wtype, *rest) in self._widgets.items():
            if wtype == "switch":
                val = rest[0].get_active()
            elif wtype == "spin":
                default_v = rkconfig.DEFAULTS.get(section, {}).get(key)
                raw_v = rest[0].get_value()
                val = float(raw_v) if isinstance(default_v, float) else int(round(raw_v))
            elif wtype == "scale":
                val = round(float(rest[0].get_value()), 3)
            elif wtype == "combo":
                row, values = rest[0], rest[1]
                idx = row.get_selected()
                val = values[idx] if idx < len(values) else values[0]
            elif wtype == "entry":
                val = rest[0].get_text().strip()
            else:
                continue
            new_cfg.setdefault(section, {})[key] = val
        new_cfg.setdefault("app", {})["desktop_engine"] = self._active_desktop_engine
        return new_cfg

    # -------------------------------------------------------------------
    # Desktop Control Engine (Tine / DeskDive) IPC, status & 1-click setup
    # -------------------------------------------------------------------
    @staticmethod
    def _ipc_request(payload: dict, timeout: float = 3.0) -> dict | None:
        c = ClientConn(str(paths.socket_path()))
        if not c.connect(timeout=1.5):
            return None
        try:
            return c.request(payload, timeout=timeout)
        except Exception:
            return None
        finally:
            c.close()

    @staticmethod
    def _escape_sub(text: str) -> str:
        return GLib.markup_escape_text(str(text or ""))

    def _apply_engine_switcher_ui(self, engine: str) -> None:
        eng = "tine" if str(engine).strip().lower() == "tine" else "deskdive"
        self._active_desktop_engine = eng
        self._updating_engine_ui = True
        try:
            self._btn_eng_tine.set_active(eng == "tine")
            self._btn_eng_deskdive.set_active(eng == "deskdive")
            self._engine_active_pill.set_text(
                "● Tine Active" if eng == "tine" else "● DeskDive Active"
            )
        finally:
            self._updating_engine_ui = False

    def _set_engine_badge(self, badge: Gtk.Label, installed: bool, ready: bool = False) -> None:
        for cls in ("engine-badge-ok", "engine-badge-warn"):
            badge.remove_css_class(cls)
        if installed:
            badge.set_text("Installed")
            badge.add_css_class("engine-badge-ok")
        else:
            badge.set_text("Missing")
            badge.add_css_class("engine-badge-warn")

    @staticmethod
    def _format_engine_detail(engine_id: str, info: dict) -> str:
        summary = str(info.get("summary") or "").strip()
        if summary:
            return summary
        installed = bool(info.get("installed"))
        if engine_id == "tine":
            if not installed:
                return "Not installed — click Install / Repair Tine"
            parts = ["Wayland"]
            if info.get("winrects_extension_enabled") or info.get("winrects_extension_installed"):
                parts.append("Visual Cursor")
            if info.get("ocr_extension_enabled") or info.get("ocr_extension_installed"):
                parts.append("Zero-Popup Capture")
            if info.get("inputd_running"):
                parts.append("inputd OK")
            return " + ".join(parts[:2]) + (f" · {' · '.join(parts[2:])}" if len(parts) > 2 else "")
        if not installed:
            return "Not installed — click Install / Repair DeskDive"
        parts = ["MCP ScreenCast"]
        if info.get("bridge_exists"):
            parts.append("Wayland Bridge")
        if info.get("uinput_accessible"):
            parts.append("/dev/uinput OK")
        return " · ".join(parts)

    def _refresh_desktop_engines(self, *, show_toast: bool = False) -> None:
        def worker() -> None:
            data = self._ipc_request({"cmd": "desktop_engines_status"}, timeout=3.0)
            if not data or not data.get("ok"):
                try:
                    from ..engine import desktop_engines

                    data = desktop_engines.get_engines_status()
                except Exception as exc:
                    err_txt = str(exc)[:80]
                    GLib.idle_add(self._on_engine_status_error, err_txt)
                    return
            inst_state = self._ipc_request({"cmd": "install_desktop_engine_status"}, timeout=2.0)
            GLib.idle_add(self._apply_desktop_engines_status, data, inst_state, show_toast)

        threading.Thread(target=worker, daemon=True, name="settings-engines-status").start()

    def _on_engine_status_error(self, err_txt: str) -> bool:
        if self._closed:
            return False
        self._tine_row.set_subtitle(self._escape_sub(f"Status unavailable: {err_txt}"))
        self._deskdive_row.set_subtitle(self._escape_sub(f"Status unavailable: {err_txt}"))
        return False

    def _apply_desktop_engines_status(
        self,
        data: dict | None,
        inst_state: dict | None = None,
        show_toast: bool = False,
    ) -> bool:
        if self._closed or not data:
            return False
        active = str(data.get("active_engine") or self._active_desktop_engine or "tine").strip().lower()
        if active in ("tine", "deskdive"):
            self._apply_engine_switcher_ui(active)
            self.cfg.setdefault("app", {})["desktop_engine"] = active

        tine_info = data.get("tine") or {}
        tine_installed = bool(tine_info.get("installed"))
        self._set_engine_badge(self._tine_badge, tine_installed, bool(tine_info.get("ready")))
        self._tine_row.set_subtitle(self._escape_sub(self._format_engine_detail("tine", tine_info)))

        dd_info = data.get("deskdive") or {}
        dd_installed = bool(dd_info.get("installed"))
        self._set_engine_badge(self._deskdive_badge, dd_installed, bool(dd_info.get("ready")))
        self._deskdive_row.set_subtitle(self._escape_sub(self._format_engine_detail("deskdive", dd_info)))

        if inst_state and inst_state.get("running") and not self._engine_installing:
            step = str(inst_state.get("step") or "Installing desktop engine…")
            pct = int(inst_state.get("percent") or 0)
            label = f"{step} ({pct}%)" if pct > 0 else step
            self._set_engine_install_busy(True, label)
            self._ensure_install_poll()

        if show_toast:
            self._toast("Desktop engine status refreshed.")
        return False

    def _on_engine_toggle_clicked(self, btn: Gtk.ToggleButton, engine: str) -> None:
        if self._updating_engine_ui or self._loading or self._closed:
            return
        if not btn.get_active():
            # Keep the currently active engine selected (segmented radio behavior)
            if engine == self._active_desktop_engine:
                self._updating_engine_ui = True
                btn.set_active(True)
                self._updating_engine_ui = False
            return
        if engine == self._active_desktop_engine:
            return

        self._apply_engine_switcher_ui(engine)
        self._engine_active_pill.set_text("Switching…")
        self._btn_eng_tine.set_sensitive(False)
        self._btn_eng_deskdive.set_sensitive(False)

        def worker(target_engine: str = engine) -> None:
            res = self._ipc_request({"cmd": "set_desktop_engine", "engine": target_engine}, timeout=4.0)
            if res is None:
                try:
                    from ..engine import desktop_engines

                    res = desktop_engines.set_active_engine(target_engine)
                except Exception as exc:
                    res = {"ok": False, "engine": target_engine, "error": str(exc)}
            GLib.idle_add(self._on_engine_switch_done, target_engine, res)

        threading.Thread(target=worker, daemon=True, name="settings-set-engine").start()

    def _on_engine_switch_done(self, requested: str, res: dict | None) -> bool:
        if self._closed:
            return False
        self._btn_eng_tine.set_sensitive(True)
        self._btn_eng_deskdive.set_sensitive(True)
        ok = bool(res and res.get("ok"))
        if ok:
            final_eng = str(res.get("engine") or requested).strip().lower()
            self._apply_engine_switcher_ui(final_eng)
            self.cfg.setdefault("app", {})["desktop_engine"] = final_eng
            try:
                self.on_save(self.cfg)
            except Exception:
                pass
            name = "Tine" if final_eng == "tine" else "DeskDive"
            synced = " · synced with OpenCode" if res.get("opencode_synced") else ""
            msg = str(res.get("message") or f"Active engine switched to {name}{synced}.")
            self._toast(msg)
            self._refresh_desktop_engines()
        else:
            err = str((res or {}).get("error") or "Failed to switch desktop engine")
            prev = str(self.cfg.get("app", {}).get("desktop_engine") or "tine")
            self._apply_engine_switcher_ui(prev)
            self._toast(f"Switch failed: {err[:90]}")
        return False

    def _set_engine_install_busy(self, busy: bool, status_text: str | None = None) -> bool:
        if self._closed:
            return False
        self._engine_installing = busy
        self._btn_install_tine.set_sensitive(not busy)
        self._btn_install_deskdive.set_sensitive(not busy)
        self._btn_install_both.set_sensitive(not busy)
        self._btn_refresh_engines.set_sensitive(not busy)
        self._engine_spinner.set_visible(busy)
        if busy:
            self._engine_spinner.start()
        else:
            self._engine_spinner.stop()
        if status_text is not None:
            self._engine_install_row.set_subtitle(self._escape_sub(status_text))
        return False

    def _ensure_install_poll(self) -> None:
        if self._install_poll_id is None and not self._closed:
            self._install_poll_id = GLib.timeout_add(700, self._poll_install_status)

    def _stop_install_poll(self) -> None:
        if self._install_poll_id is not None:
            try:
                GLib.source_remove(self._install_poll_id)
            except Exception:
                pass
            self._install_poll_id = None

    def _start_engine_install(self, target: str) -> None:
        if self._engine_installing or self._closed:
            return
        labels = {"tine": "Tine", "deskdive": "DeskDive", "both": "Tine & DeskDive"}
        nice = labels.get(target, target)
        self._set_engine_install_busy(True, f"Starting {nice} install / repair…")
        self._toast(f"Installing {nice} in the background…")

        def worker(eng_target: str = target, label: str = nice) -> None:
            res = self._ipc_request({"cmd": "install_desktop_engine", "engine": eng_target}, timeout=4.0)
            if res is not None:
                if res.get("ok") or res.get("running"):
                    step = str(res.get("step") or f"Installing {label}…")
                    GLib.idle_add(self._on_install_started_ipc, step)
                else:
                    err = str(res.get("error") or f"Could not start {label} install")
                    GLib.idle_add(self._finish_engine_install, False, err, None)
                return

            # Daemon offline fallback: run directly in background thread without blocking GTK
            try:
                from ..engine import desktop_engines

                def _cb(*cb_args, **cb_kwargs) -> None:
                    if cb_args and isinstance(cb_args[0], dict):
                        ev = cb_args[0]
                        step_txt = str(ev.get("step") or ev.get("message") or "Installing…")
                        pct = int(ev.get("percent") or 0)
                    else:
                        step_txt = str(cb_args[0]) if cb_args else str(cb_kwargs.get("step") or "Installing…")
                        pct = int(cb_args[1]) if len(cb_args) > 1 else int(cb_kwargs.get("percent") or 0)
                    txt = f"{step_txt} ({pct}%)" if pct > 0 else step_txt
                    GLib.idle_add(self._set_engine_install_busy, True, txt)

                out = desktop_engines.install_engine(eng_target, progress_cb=_cb)
                ok = bool(out.get("ok", True))
                msg = str(out.get("message") or (f"{label} ready." if ok else f"{label} install failed."))
                engines_data = out.get("engines") or desktop_engines.get_engines_status()
                GLib.idle_add(self._finish_engine_install, ok, msg, engines_data)
            except Exception as exc:
                err_msg = f"{label} install error: {str(exc)[:90]}"
                GLib.idle_add(self._finish_engine_install, False, err_msg, None)

        threading.Thread(target=worker, daemon=True, name=f"settings-install-{target}").start()

    def _on_install_started_ipc(self, step: str) -> bool:
        if self._closed:
            return False
        self._engine_install_row.set_subtitle(self._escape_sub(step))
        self._ensure_install_poll()
        return False

    def _poll_install_status(self) -> bool:
        if self._closed or not self._engine_installing:
            self._install_poll_id = None
            return False
        if self._install_poll_inflight:
            return True
        self._install_poll_inflight = True

        def worker() -> None:
            res = self._ipc_request({"cmd": "install_desktop_engine_status"}, timeout=2.5)
            GLib.idle_add(self._handle_install_poll_result, res)

        threading.Thread(target=worker, daemon=True, name="settings-install-poll").start()
        return True

    def _handle_install_poll_result(self, res: dict | None) -> bool:
        self._install_poll_inflight = False
        if self._closed or not self._engine_installing:
            return False
        if not res:
            return False
        running = bool(res.get("running"))
        step = str(res.get("step") or "Working…")
        pct = int(res.get("percent") or 0)
        if running:
            txt = f"{step} ({pct}%)" if pct > 0 else step
            self._engine_install_row.set_subtitle(self._escape_sub(txt))
            return False
        ok = bool(res.get("result_ok", True))
        msg = str(res.get("message") or step or ("Installation complete." if ok else "Installation failed."))
        self._finish_engine_install(ok, msg, res.get("engines"))
        return False

    def _finish_engine_install(self, ok: bool, message: str, engines_data: dict | None) -> bool:
        self._stop_install_poll()
        if self._closed:
            return False
        self._set_engine_install_busy(False, message)
        self._toast(message[:110])
        if engines_data:
            self._apply_desktop_engines_status(engines_data)
        self._refresh_desktop_engines()
        return False

    def _set_preview_busy(self, busy: bool, status_text: str | None = None) -> bool:
        if self._closed:
            return False
        self._testing_voice = busy
        self._btn_test_ar.set_sensitive(not busy)
        self._btn_test_en.set_sensitive(not busy)
        self._btn_test_stop.set_sensitive(busy)
        if status_text is not None:
            self._preview_row.set_subtitle(status_text)
        return False

    def _refresh_laya_status(self) -> None:
        def worker() -> None:
            text = "Laya status unavailable"
            try:
                from ..engine.laya_decision import LayaDecisionEngine

                eng = LayaDecisionEngine(self.cfg)
                st = eng.status()
                if st["installed"]:
                    text = f"Installed · device={st['device']} · weights cached"
                elif st["package_available"]:
                    text = "Package installed · weights not cached yet (use Setup Wizard)"
                else:
                    text = "Heuristic fallback active (optional `laya` package not installed)"
                conn = ClientConn(str(paths.socket_path()))
                reply = conn.request({"cmd": "decision_status"}, timeout=1.5) if conn.connect(timeout=1.0) else None
                conn.close()
                if isinstance(reply, dict) and reply.get("ok"):
                    state_lbl = "Ready" if reply.get("ready") else ("Loading…" if reply.get("loading") else "Standby")
                    avg = reply.get("avg_latency_ms", 0.0)
                    text = f"{state_lbl} · {reply.get('engine')} on {reply.get('device')} · avg {avg:.0f} ms"
            except Exception:
                pass
            if not self._closed:
                GLib.idle_add(lambda t=text: self._laya_status_row.set_subtitle(t) or False)

        threading.Thread(target=worker, daemon=True, name="laya-status").start()

    def _on_test_laya(self, _btn) -> None:
        self._laya_status_row.set_subtitle("Testing decision inference…")

        def worker() -> None:
            sample = "Open Vivaldi and search YouTube"
            msg = "Test unavailable"
            try:
                conn = ClientConn(str(paths.socket_path()))
                reply = conn.request({"cmd": "decision_test", "text": sample}, timeout=5.0) if conn.connect(timeout=1.0) else None
                conn.close()
                if isinstance(reply, dict) and reply.get("ok"):
                    msg = (
                        f"{reply.get('engine')} ({reply.get('device')}): "
                        f"route={reply.get('route')} ({float(reply.get('route_confidence', 0))*100:.0f}%), "
                        f"tier={reply.get('brain_tier')}, risk={float(reply.get('risk_prob', 0))*100:.0f}% · "
                        f"{float(reply.get('latency_ms', 0)):.0f} ms"
                    )
            except Exception:
                from ..engine.laya_decision import heuristic_decide

                res = heuristic_decide(sample)
                msg = f"Heuristic: route={res.route} ({res.route_confidence*100:.0f}%), tier={res.brain_tier}, {res.latency_ms:.1f} ms"
            if not self._closed:
                GLib.idle_add(lambda t=msg: self._laya_status_row.set_subtitle(t) or False)

        threading.Thread(target=worker, daemon=True, name="laya-test").start()

    def _on_run_wizard(self, _btn) -> None:
        app = self.get_application()
        if app is not None and hasattr(app, "_run_wizard"):
            app._run_wizard()
            self.close()

    def _stop_test_voice(self) -> None:
        if self._test_speaker is not None:
            try:
                self._test_speaker.stop()
            except Exception:
                pass
        self._set_preview_busy(False, "Preview stopped.")

    def _test_voice(self, lang: str) -> None:
        if self._testing_voice:
            return
        sample_cfg = self._collect_cfg()
        sample_cfg.setdefault("voice", {})["speak"] = True
        uname = str((sample_cfg.get("app") or {}).get("user_name") or "").strip()
        if not uname or uname.lower() == "user":
            greet_en, greet_ar = "Hey there", "أهلاً بك"
        else:
            greet_en, greet_ar = f"Hey {uname}", f"أهلاً {uname}"
        if lang == "ar":
            sample_cfg["voice"]["arabic_tts_enabled"] = True
            text = f"{greet_ar}، هذا اختبار مباشر لصوت جارفس الآن."
        else:
            text = f"{greet_en}, this is a live preview of your active Jarvis voice."

        self._set_preview_busy(True, "Synthesizing preview…")

        def worker() -> None:
            t0 = time.monotonic()
            sp = tts.Speaker(sample_cfg)
            self._test_speaker = sp
            try:
                ok = sp.say(text, lang)
                st = sp.status()
                provider = st.get("last_provider") or sample_cfg["voice"].get("tts_provider", "unknown")
                elapsed = int((time.monotonic() - t0) * 1000)
                if ok:
                    msg = f"Preview played via {provider} ({elapsed} ms)"
                else:
                    err = (st.get("last_error") or "synthesis failed")[:90]
                    msg = f"Preview failed ({provider}): {err}"
            except Exception as exc:
                msg = f"Preview error: {exc}"
            finally:
                try:
                    sp.cleanup()
                except Exception:
                    pass
                if self._test_speaker is sp:
                    self._test_speaker = None
            GLib.idle_add(self._set_preview_busy, False, msg)
            GLib.idle_add(self._toast, msg)

        threading.Thread(target=worker, daemon=True, name="voice-preview").start()

    def _test_deskdive(self) -> None:
        eng_name = "Tine" if self._active_desktop_engine == "tine" else "DeskDive"
        self._toast(f"Testing {eng_name} Wayland capture…")

        def worker(name: str = eng_name) -> None:
            from ..engine.deskdive_bridge import DeskDiveLiveClient

            dd = DeskDiveLiveClient()
            try:
                obs = dd.observe(max_size=(1280, 720))
                ms = obs["dt_ms"]
                win = (obs.get("window") or "")[:40]
                obs_eng = str(obs.get("engine") or "").strip().lower()
                lbl = "Tine" if obs_eng == "tine" else ("DeskDive" if obs_eng == "deskdive" else name)
                msg = f"{lbl} OK · {ms:.0f} ms" + (f" · {win}" if win else "")
                GLib.idle_add(self._dd_status_row.set_subtitle, self._escape_sub(msg))
                GLib.idle_add(self._toast, msg)
            except Exception as exc:
                err = f"{name} error: {str(exc)[:80]}"
                GLib.idle_add(self._dd_status_row.set_subtitle, self._escape_sub(err))
                GLib.idle_add(self._toast, err)
            finally:
                dd.close()

        threading.Thread(target=worker, daemon=True, name="settings-test-dd").start()

    def _hide_vcursor_now(self) -> None:
        vcursor_client.hide()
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
        self._toast("AI cursor hidden.")

    def _set_vcursor_idle(self, seconds: int) -> None:
        entry = self._widgets.get(("vcursor", "auto_hide_seconds"))
        if entry and entry[0] == "spin":
            entry[1].set_value(float(seconds))
        self.cfg.setdefault("vcursor", {})["auto_hide_seconds"] = int(seconds)
        rkconfig.save(self.cfg)
        label = "Never" if seconds == 0 else (f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds}s")
        self._toast(f"AI cursor auto-hide set to: {label}")

    def _restart_vcursor(self) -> None:
        self._toast("Starting Holographic Virtual AI Cursor…")

        def worker() -> None:
            subprocess.run(
                ["systemctl", "--user", "restart", "jarvis-vcursor.service"],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.8)
            ok = vcursor_client.socket_path().exists()
            sub = (
                "Active — shows visible glowing pointer & click ripples on every AI action"
                if ok else "Could not start Virtual Cursor service"
            )
            GLib.idle_add(self._vcursor_row.set_subtitle, self._escape_sub(sub))
            GLib.idle_add(self._toast, "Virtual AI Cursor active." if ok else "Virtual Cursor failed to start.")

        threading.Thread(target=worker, daemon=True, name="settings-vcursor").start()

    def _restart_phone_tunnel(self) -> None:
        self._toast("Starting Cloudflare HTTPS phone tunnel…")

        def worker() -> None:
            subprocess.run(
                ["systemctl", "--user", "restart", "jarvis-phone.service"],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for _ in range(16):
                time.sleep(0.7)
                url = phone_caller.get_live_phone_url(incoming=False).split("?")[0]
                active = subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", "jarvis-phone.service"],
                    check=False,
                ).returncode == 0
                if active and "trycloudflare.com" in url:
                    GLib.idle_add(self._phone_tunnel_row.set_subtitle, f"Online · {url}")
                    GLib.idle_add(self._toast, f"Cloudflare tunnel online: {url}")
                    return
            GLib.idle_add(self._phone_tunnel_row.set_subtitle, "Tunnel starting — check status in a moment")
            GLib.idle_add(self._toast, "Cloudflare tunnel service restarted.")

        threading.Thread(target=worker, daemon=True, name="settings-phone-tunnel").start()

    def _preview_mouse(self) -> None:
        self._toast("Gliding DeskDive + Holographic Virtual Cursor…")

        def worker() -> None:
            try:
                if not vcursor_client.socket_path().exists():
                    subprocess.run(
                        ["systemctl", "--user", "start", "jarvis-vcursor.service"],
                        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    time.sleep(0.6)
                inp = desk.get_input()
                _, _, w, h, _, _ = desk.display_layout()
                cx, cy = w // 2, h // 2
                pts = [
                    (cx - 240, cy - 120, "DeskDive · Virtual Cursor"),
                    (cx + 240, cy - 120, "DeskDive · Wayland Synced"),
                    (cx + 240, cy + 120, "DeskDive · Click Target"),
                    (cx, cy, "DeskDive · Ready"),
                ]
                for x, y, lbl in pts:
                    vcursor_client.point(x, y, lbl, mode="look", ripple=True, ttl_ms=4000)
                    inp.move(x, y, smooth=True)
                    time.sleep(0.18)
                GLib.idle_add(self._toast, "DeskDive & Virtual Cursor verified.")
            except Exception as exc:
                GLib.idle_add(self._toast, f"Cursor preview failed: {exc}")

        threading.Thread(target=worker, daemon=True, name="mouse-preview").start()

    def _trigger_phone_call(self, delay_seconds: int) -> None:
        def worker() -> None:
            reason = (
                "جارفس يتصل بك الآن من إعدادات الكمبيوتر!"
                if delay_seconds == 0
                else "مكالمة مجدولة من جارفس بعد 15 ثانية!"
            )
            res = phone_caller.schedule_call_user(
                reason, delay_seconds=delay_seconds, ring_phone=True, include_voice=(delay_seconds == 0),
            )
            if res.get("ok"):
                msg = (
                    "Scheduled incoming phone call in 15 seconds."
                    if delay_seconds > 0
                    else "Ringing your phone now!"
                )
            else:
                msg = "Could not reach phone server."
            GLib.idle_add(self._toast, msg)

        threading.Thread(target=worker, daemon=True, name="settings-ring").start()

    def _ensure_tray(self) -> None:
        def worker() -> None:
            subprocess.run(
                ["systemctl", "--user", "start", "jarvis-rk-800-tray.service"],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            GLib.idle_add(self._toast, "Jarvis tray service started.")

        threading.Thread(target=worker, daemon=True, name="ensure-tray").start()

    def _toast(self, text: str) -> bool:
        if self._closed:
            return False
        try:
            self.add_toast(Adw.Toast.new(text))
        except Exception:
            pass
        return False

    def _save_fish_key(self) -> None:
        if not hasattr(self, "_fish_key_entry"):
            return
        key = self._fish_key_entry.get_text().strip()
        sec = paths.CONFIG_DIR / "secrets.env"
        lines: list[str] = []
        if sec.is_file():
            for line in sec.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip().startswith("FISH_API_KEY="):
                    lines.append(line)
        if key:
            lines.append(f"FISH_API_KEY={key}")
            os.environ["FISH_API_KEY"] = key
        sec.parent.mkdir(parents=True, exist_ok=True)
        sec.write_text(("\n".join(lines).strip() + "\n") if lines else "", encoding="utf-8")
        try:
            os.chmod(sec, 0o600)
        except OSError:
            pass

    def _save_now(self, *, show_toast: bool = True) -> dict:
        self._save_fish_key()
        new_cfg = self._collect_cfg()
        rkconfig.save(new_cfg)
        self.cfg = new_cfg
        self.on_save(new_cfg)
        if show_toast:
            self._toast("Settings applied live.")
        return new_cfg

    def _on_save(self, _btn) -> None:
        self._save_now(show_toast=True)

    # ------------------------------------------------------------------
    # Local Qwen2.5-Omni-3B lifecycle controls
    # ------------------------------------------------------------------
    def _refresh_omni_status(self) -> None:
        def worker() -> None:
            try:
                from ..engine import omni_local

                st = omni_local.status()
            except Exception as exc:
                st = {"installed": False, "running": False, "error": str(exc)}
            GLib.idle_add(self._apply_omni_status, st)

        threading.Thread(target=worker, daemon=True, name="settings-omni-status").start()

    def _apply_omni_status(self, st: dict) -> bool:
        if self._closed or not hasattr(self, "_omni_status_row"):
            return False
        installed = bool(st.get("installed"))
        running = bool(st.get("running"))
        gb = st.get("model_gb", 0)
        if not installed:
            sub = "Not installed — run download to place Qwen2.5-Omni-3B GGUFs under ~/.local/share/jarvis-rk-800/models/"
            self._omni_toggle_btn.set_sensitive(False)
            self._omni_toggle_btn.set_label("Missing")
        elif running:
            sub = f"Running on {st.get('url', '127.0.0.1:11435')} · {gb} GB loaded on GPU"
            self._omni_toggle_btn.set_sensitive(True)
            self._omni_toggle_btn.set_label("Stop")
            self._omni_toggle_btn.remove_css_class("suggested-action")
            self._omni_toggle_btn.add_css_class("destructive-action")
        else:
            sub = f"Installed ({gb} GB) · Stopped (0 MiB VRAM in use)"
            self._omni_toggle_btn.set_sensitive(True)
            self._omni_toggle_btn.set_label("Start")
            self._omni_toggle_btn.remove_css_class("destructive-action")
            self._omni_toggle_btn.add_css_class("suggested-action")
        self._omni_status_row.set_subtitle(self._escape_sub(sub))
        return False

    def _on_omni_toggle(self, _btn) -> None:
        self._omni_toggle_btn.set_sensitive(False)
        is_stop = self._omni_toggle_btn.get_label() == "Stop"
        self._omni_status_row.set_subtitle("Stopping Omni 3B…" if is_stop else "Loading Qwen2.5-Omni-3B onto GPU…")

        def worker() -> None:
            from ..engine import omni_local

            ok, msg = omni_local.stop() if is_stop else omni_local.start()
            GLib.idle_add(self._toast, msg)
            st = omni_local.status()
            GLib.idle_add(self._apply_omni_status, st)

        threading.Thread(target=worker, daemon=True, name="settings-omni-toggle").start()

    def _on_omni_test(self, _btn) -> None:
        self._omni_test_btn.set_sensitive(False)
        self._omni_status_row.set_subtitle("Testing Arabic prompt on Qwen2.5-Omni-3B…")

        def worker() -> None:
            try:
                from ..engine import omni_local

                reply, ms = omni_local.chat(
                    [{"role": "user", "content": "مرحباً، عرّف بنفسك بجملة عربية قصيرة جداً."}],
                    max_tokens=80,
                    auto_start=True,
                )
                msg = f"Omni ({ms:.0f} ms): {reply[:90]}"
                GLib.idle_add(self._toast, msg)
            except Exception as exc:
                GLib.idle_add(self._toast, f"Omni test failed: {exc}")
            finally:
                GLib.idle_add(self._omni_test_btn.set_sensitive, True)
                self._refresh_omni_status()

        threading.Thread(target=worker, daemon=True, name="settings-omni-test").start()

    def reload(self, cfg: dict) -> None:
        self._loading = True
        try:
            self.cfg = cfg
            for (section, key), (wtype, *rest) in self._widgets.items():
                val = cfg.get(section, {}).get(key)
                if val is None:
                    continue
                if wtype == "switch":
                    rest[0].set_active(bool(val))
                elif wtype == "spin":
                    rest[0].set_value(float(val))
                elif wtype == "scale":
                    rest[0].set_value(float(val))
                elif wtype == "combo":
                    row, values = rest[0], rest[1]
                    try:
                        row.set_selected(values.index(val))
                    except ValueError:
                        pass
                elif wtype == "entry":
                    rest[0].set_text(str(val))
            eng = str(cfg.get("app", {}).get("desktop_engine") or "").strip().lower()
            if eng in ("tine", "deskdive"):
                self._apply_engine_switcher_ui(eng)
            self._sync_provider_visibility()
        finally:
            self._loading = False
