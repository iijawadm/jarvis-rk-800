"""Interactive 5-step Fluid Glass Setup Wizard for Jarvis RK 800.

Auto-opens on first run (`app.setup_complete == false`) and can be re-launched
anytime via Settings -> "Run Setup Wizard" or `jarvis-rk-800 setup`.

Steps:
1. Identity & Languages (user name, EN/AR/Bilingual, floating widget style)
2. AI Brain & Laya System-1 Decision Engine (primary brain, Ollama probe, Laya
   status + 1-click download/warm, optional BYOK API keys stored chmod 0600)
3. Voice, Mic & TTS (zero-key Edge / local faster-whisper defaults + preview)
4. Desktop Control & Obsidian Mind (Tine vs DeskDive readiness/install, Vault
   folder picker + 1-click "Initialize Obsidian Mind Vault")
5. Ready to Launch (summary + saves config, seeds SOUL/MEMORY, reloads engine)
"""
from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from .. import config as rkconfig
from .. import paths
from ..engine import capture, desktop_engines, stt, tts
from ..engine.laya_decision import LayaDecisionEngine
from ..engine.memory import Memory

SECRETS_ENV = paths.CONFIG_DIR / "secrets.env"
STEPS = ("identity", "brain", "voice", "desktop", "done")
STEP_TITLES = {
    "identity": "1 / 5 · Identity & Languages",
    "brain": "2 / 5 · AI Brain & Laya",
    "voice": "3 / 5 · Voice & Microphone",
    "desktop": "4 / 5 · Desktop & Obsidian Mind",
    "done": "5 / 5 · Ready to Launch",
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _save_optional_keys(keys: dict[str, str]) -> None:
    """Persist non-empty optional BYOK API keys to ~/.config/jarvis-rk-800/secrets.env (0600)."""
    clean = {k: v.strip() for k, v in keys.items() if v.strip()}
    if not clean:
        return
    paths.ensure_dirs()
    existing: dict[str, str] = {}
    if SECRETS_ENV.is_file():
        for line in SECRETS_ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            existing[k.strip()] = v.strip()
    existing.update(clean)
    lines = ["# Optional API keys for Jarvis RK 800 (chmod 0600, never commit)"]
    for k, v in sorted(existing.items()):
        lines.append(f"{k}={v}")
    SECRETS_ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(SECRETS_ENV, 0o600)
    except OSError:
        pass


def init_obsidian_mind_vault(vault_root: Path) -> tuple[bool, str]:
    """Copy bundled `brain/obsidian-vault-template/` safely without overwriting user notes."""
    template_dir = _repo_root() / "brain" / "obsidian-vault-template"
    if not template_dir.is_dir():
        return False, "Bundled Obsidian vault template not found."
    vault_root = vault_root.expanduser()
    brain_dst = vault_root / "Jarvis Brain"
    created = 0
    try:
        brain_dst.mkdir(parents=True, exist_ok=True)
        for src in template_dir.rglob("*"):
            if not src.is_file():
                continue
            rel = src.relative_to(template_dir)
            if rel.parts and rel.parts[0] == ".obsidian":
                dst = vault_root / rel
            else:
                dst = brain_dst / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                shutil.copy2(src, dst)
                created += 1
        return True, f"Initialized Obsidian Mind ({created} new files) at {brain_dst}"
    except OSError as exc:
        return False, f"Vault init failed: {exc}"


class WizardWindow(Adw.Window):
    def __init__(self, app, cfg: dict, on_done: Callable[[dict], None]):
        super().__init__(application=app, title="Jarvis RK 800 — Setup Wizard")
        self.cfg = cfg
        self.on_done = on_done
        self.set_default_size(680, 620)
        self.add_css_class("jarvis-window")
        self.add_css_class("fluid-settings")

        self._step_idx = 0
        self._closed = False
        self._pulse_id: int | None = None
        self.connect("close-request", self._on_close)

        header = Adw.HeaderBar()
        self._step_lbl = Gtk.Label(label=STEP_TITLES["identity"])
        self._step_lbl.add_css_class("dim-label")
        header.set_title_widget(self._step_lbl)

        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        shell.append(header)

        self._progress = Gtk.ProgressBar()
        self._progress.set_fraction(0.2)
        self._progress.set_margin_start(18)
        self._progress.set_margin_end(18)
        self._progress.set_margin_top(6)
        shell.append(self._progress)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._stack.set_vexpand(True)
        shell.append(self._stack)

        # Navigation bar
        nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        nav.set_margin_top(10)
        nav.set_margin_bottom(14)
        nav.set_margin_start(22)
        nav.set_margin_end(22)

        self._back_btn = Gtk.Button(label="Back")
        self._back_btn.add_css_class("glass-pill")
        self._back_btn.connect("clicked", self._on_back)
        nav.append(self._back_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        nav.append(spacer)

        self._skip_btn = Gtk.Button(label="Skip Setup")
        self._skip_btn.add_css_class("flat")
        self._skip_btn.connect("clicked", self._on_finish)
        nav.append(self._skip_btn)

        self._next_btn = Gtk.Button(label="Continue")
        self._next_btn.add_css_class("suggested-action")
        self._next_btn.add_css_class("glass-pill")
        self._next_btn.connect("clicked", self._on_next)
        nav.append(self._next_btn)

        shell.append(nav)
        self.set_content(shell)

        self._build_identity_page()
        self._build_brain_page()
        self._build_voice_page()
        self._build_desktop_page()
        self._build_done_page()

        self._sync_nav()
        self._refresh_laya_status()
        self._refresh_desktop_status()

    def _on_close(self, _win) -> bool:
        self._closed = True
        if self._pulse_id is not None:
            try:
                GLib.source_remove(self._pulse_id)
            except Exception:
                pass
            self._pulse_id = None
        return False

    def _wrap_page(self, child: Gtk.Widget) -> Gtk.ScrolledWindow:
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_vexpand(True)
        clamp = Adw.Clamp(maximum_size=600)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(16)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)
        clamp.set_child(child)
        sw.set_child(clamp)
        return sw

    def _sync_nav(self) -> None:
        key = STEPS[self._step_idx]
        self._stack.set_visible_child_name(key)
        self._step_lbl.set_text(STEP_TITLES[key])
        self._progress.set_fraction((self._step_idx + 1) / len(STEPS))
        self._back_btn.set_sensitive(self._step_idx > 0)
        if key == "done":
            self._collect_into_cfg()
            self._update_summary()
            self._next_btn.set_label("Launch Jarvis RK 800")
            self._skip_btn.set_visible(False)
        else:
            self._next_btn.set_label("Continue")
            self._skip_btn.set_visible(True)

    def _on_back(self, _btn) -> None:
        if self._step_idx > 0:
            self._step_idx -= 1
            self._sync_nav()

    def _on_next(self, _btn) -> None:
        if self._step_idx < len(STEPS) - 1:
            self._step_idx += 1
            self._sync_nav()
        else:
            self._on_finish(None)

    # ------------------------------------------------------------------
    # Step 1: Identity & Languages
    # ------------------------------------------------------------------
    def _build_identity_page(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        icon_path = _repo_root() / "assets" / "icon" / "jarvis-rk-800-128.png"
        if icon_path.is_file():
            pic = Gtk.Picture.new_for_filename(str(icon_path))
            pic.set_size_request(76, 76)
            pic.set_halign(Gtk.Align.CENTER)
            hero.append(pic)
        title = Gtk.Label(label="Welcome to Jarvis RK 800", css_classes=["title-1"], halign=Gtk.Align.CENTER)
        sub = Gtk.Label(
            label="Your bilingual Linux AI companion — powered by Laya System-1,\nOpenCode, Ollama, Tine/DeskDive, and Obsidian Mind.",
            justify=Gtk.Justification.CENTER,
            halign=Gtk.Align.CENTER,
            css_classes=["dim-label"],
        )
        hero.append(title)
        hero.append(sub)
        box.append(hero)

        id_group = Adw.PreferencesGroup(title="Identity")
        self._name_row = Adw.EntryRow(title="What should Jarvis call you?")
        self._name_row.set_text(str(self.cfg.get("app", {}).get("user_name") or "User"))
        id_group.add(self._name_row)

        self._lang_en = Gtk.CheckButton(active="en" in (self.cfg.get("voice", {}).get("languages") or ["en", "ar"]))
        en_row = Adw.ActionRow(title="English", subtitle="Voice, UI, and Laya routing")
        en_row.add_prefix(self._lang_en)
        en_row.set_activatable_widget(self._lang_en)
        id_group.add(en_row)

        self._lang_ar = Gtk.CheckButton(active="ar" in (self.cfg.get("voice", {}).get("languages") or ["en", "ar"]))
        ar_row = Adw.ActionRow(title="Arabic (العربية)", subtitle="Natural bilingual Arabic voice &amp; Laya routing")
        ar_row.add_prefix(self._lang_ar)
        ar_row.set_activatable_widget(self._lang_ar)
        id_group.add(ar_row)

        self._orb_row = Adw.ComboRow(title="Floating companion style")
        self._orb_styles = ["face", "orb"]
        self._orb_row.set_model(Gtk.StringList.new(["EMO OLED Robot Face", "Liquid Glass Sphere"]))
        cur_orb = str(self.cfg.get("orb", {}).get("style") or "face")
        self._orb_row.set_selected(self._orb_styles.index(cur_orb) if cur_orb in self._orb_styles else 0)
        id_group.add(self._orb_row)

        box.append(id_group)
        self._stack.add_named(self._wrap_page(box), "identity")

    # ------------------------------------------------------------------
    # Step 2: AI Brain & Laya Decision Engine
    # ------------------------------------------------------------------
    def _build_brain_page(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        b_group = Adw.PreferencesGroup(
            title="AI Brain Routing",
            description="Combine free OpenCode models, Auto Router, and local Ollama offline fallback.",
        )
        self._brain_ids = ["mimo", "free_llm", "local"]
        self._brain_row = Adw.ComboRow(title="Primary Brain")
        self._brain_row.set_model(Gtk.StringList.new([
            "OpenCode Free Pool (Recommended)",
            "Free-LLM Auto Router (auto:fast)",
            "Local Ollama (100% Offline)",
        ]))
        cur_b = str(self.cfg.get("brain", {}).get("primary") or "mimo")
        self._brain_row.set_selected(self._brain_ids.index(cur_b) if cur_b in self._brain_ids else 0)
        b_group.add(self._brain_row)

        self._ollama_url_row = Adw.EntryRow(title="Ollama URL")
        self._ollama_url_row.set_text(str(self.cfg.get("local", {}).get("url") or "http://127.0.0.1:11434"))
        b_group.add(self._ollama_url_row)

        self._ollama_model_row = Adw.EntryRow(title="Local Ollama model")
        self._ollama_model_row.set_text(str(self.cfg.get("local", {}).get("model") or "qwen3-vl:4b"))
        b_group.add(self._ollama_model_row)
        box.append(b_group)

        # Laya System-1 Decision Engine
        l_group = Adw.PreferencesGroup(
            title="Laya System-1 Decision Engine (Apache-2.0)",
            description="Non-autoregressive bilingual router &amp; high-risk safety gate.",
        )
        self._laya_switch = Adw.SwitchRow(
            title="Enable Laya decision model",
            subtitle="Auto-uses GPU only if >= 1.8 GB VRAM is free; otherwise runs safely on CPU",
            active=bool(self.cfg.get("decision", {}).get("enabled", True)),
        )
        l_group.add(self._laya_switch)

        self._laya_devs = ["auto", "cpu", "cuda"]
        self._laya_dev_row = Adw.ComboRow(title="Laya compute device")
        self._laya_dev_row.set_model(Gtk.StringList.new(["Auto (VRAM-safe)", "CPU", "CUDA GPU"]))
        cur_d = str(self.cfg.get("decision", {}).get("device") or "auto")
        self._laya_dev_row.set_selected(self._laya_devs.index(cur_d) if cur_d in self._laya_devs else 0)
        l_group.add(self._laya_dev_row)

        self._laya_status_row = Adw.ActionRow(title="Model readiness", subtitle="Checking…")
        self._laya_dl_btn = Gtk.Button(label="Download / Verify", valign=Gtk.Align.CENTER)
        self._laya_dl_btn.add_css_class("glass-pill")
        self._laya_dl_btn.add_css_class("glass-pill-sm")
        self._laya_dl_btn.connect("clicked", self._on_laya_download)
        self._laya_status_row.add_suffix(self._laya_dl_btn)
        l_group.add(self._laya_status_row)
        box.append(l_group)

        # Optional BYOK keys
        k_group = Adw.PreferencesGroup(
            title="Optional API Keys (Private · chmod 0600)",
            description="Leave blank to run completely free with OpenCode, Ollama &amp; Edge voices.",
        )
        exp = Adw.ExpanderRow(title="Add BYOK keys (Gemini, Groq, OpenRouter)")
        self._key_gemini = Adw.PasswordEntryRow(title="GEMINI_API_KEY")
        self._key_groq = Adw.PasswordEntryRow(title="GROQ_API_KEY")
        self._key_openrouter = Adw.PasswordEntryRow(title="OPENROUTER_API_KEY")
        exp.add_row(self._key_gemini)
        exp.add_row(self._key_groq)
        exp.add_row(self._key_openrouter)
        k_group.add(exp)
        box.append(k_group)

        self._stack.add_named(self._wrap_page(box), "brain")

    def _refresh_laya_status(self) -> None:
        def worker() -> None:
            eng = LayaDecisionEngine(self.cfg)
            st = eng.status()
            if st["installed"]:
                msg = f"Cached &amp; ready · recommended device: {st['device']}"
                btn_lbl = "Ready"
            elif st["package_available"]:
                msg = "Package installed — click to download multilingual weights"
                btn_lbl = "Download Weights"
            else:
                msg = "Optional `laya` package absent (heuristic 0 ms fallback active)"
                btn_lbl = "Unavailable"
            if not self._closed:
                def _apply() -> bool:
                    self._laya_status_row.set_subtitle(msg.replace("&", "&amp;") if "&amp;" not in msg else msg)
                    self._laya_dl_btn.set_label(btn_lbl)
                    self._laya_dl_btn.set_sensitive(bool(st["package_available"]))
                    return False
                GLib.idle_add(_apply)

        threading.Thread(target=worker, daemon=True).start()

    def _on_laya_download(self, _btn) -> None:
        self._laya_dl_btn.set_sensitive(False)
        self._laya_status_row.set_subtitle("Loading / downloading Laya multilingual weights…")

        def worker() -> None:
            eng = LayaDecisionEngine(self.cfg)
            ok, msg = eng.download_weights(
                progress_cb=lambda m: GLib.idle_add(lambda t=m: self._laya_status_row.set_subtitle(t) or False)
            )
            if not self._closed:
                def _done() -> bool:
                    self._laya_status_row.set_subtitle(msg.replace("&", "&amp;") if "&amp;" not in msg else msg)
                    self._laya_dl_btn.set_label("Ready" if ok else "Retry")
                    self._laya_dl_btn.set_sensitive(True)
                    return False
                GLib.idle_add(_done)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Step 3: Voice, Mic & TTS
    # ------------------------------------------------------------------
    def _build_voice_page(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        v_group = Adw.PreferencesGroup(
            title="Voice Synthesis &amp; Speech Recognition",
            description="Edge Neural TTS &amp; local faster-whisper work out of the box with zero API keys.",
        )
        self._tts_ids = ["edge", "voicebox", "gemini", "piper", "groq", "fish"]
        self._tts_row = Adw.ComboRow(title="Voice provider (TTS)")
        self._tts_row.set_model(Gtk.StringList.new([
            "Edge Neural (Zero-Key Free Default)",
            "Voicebox (Local GPU Cloning)",
            "Gemini TTS (Requires GEMINI_API_KEY)",
            "Piper (100% Offline Local)",
            "Groq Orpheus (Requires GROQ_API_KEY)",
            "Fish Audio (Requires key)",
        ]))
        cur_t = str(self.cfg.get("voice", {}).get("tts_provider") or "edge")
        self._tts_row.set_selected(self._tts_ids.index(cur_t) if cur_t in self._tts_ids else 0)
        v_group.add(self._tts_row)

        self._stt_ids = ["local", "groq", "auto"]
        self._stt_row = Adw.ComboRow(title="Speech recognition (STT)")
        self._stt_row.set_model(Gtk.StringList.new([
            "Local faster-whisper (Zero-Key Offline)",
            "Groq Whisper (Ultra-Fast Cloud)",
            "Auto (Groq → Local)",
        ]))
        cur_s = str(self.cfg.get("voice", {}).get("stt_provider") or "local")
        self._stt_row.set_selected(self._stt_ids.index(cur_s) if cur_s in self._stt_ids else 0)
        v_group.add(self._stt_row)

        self._speak_switch = Adw.SwitchRow(
            title="Speak replies aloud",
            subtitle="Disable if you prefer text-only silent mode",
            active=bool(self.cfg.get("voice", {}).get("speak", True)),
        )
        v_group.add(self._speak_switch)
        box.append(v_group)

        t_group = Adw.PreferencesGroup(title="Optional Audio Checks (Skippable)")
        self._tts_test_row = Adw.ActionRow(title="Test speaker output", subtitle="Plays a short greeting")
        tts_btn = Gtk.Button(label="Play Sample", valign=Gtk.Align.CENTER)
        tts_btn.add_css_class("glass-pill")
        tts_btn.add_css_class("glass-pill-sm")
        tts_btn.connect("clicked", self._on_tts_play)
        self._tts_test_row.add_suffix(tts_btn)
        t_group.add(self._tts_test_row)

        self._stt_test_row = Adw.ActionRow(title="Test microphone", subtitle="Records 3 seconds and transcribes")
        stt_btn = Gtk.Button(label="Test Mic", valign=Gtk.Align.CENTER)
        stt_btn.add_css_class("glass-pill")
        stt_btn.add_css_class("glass-pill-sm")
        stt_btn.connect("clicked", self._on_stt_test)
        self._stt_test_row.add_suffix(stt_btn)
        t_group.add(self._stt_test_row)
        box.append(t_group)

        self._stack.add_named(self._wrap_page(box), "voice")

    def _on_tts_play(self, btn) -> None:
        self._collect_into_cfg()
        lang = "en" if self._lang_en.get_active() else "ar"
        sample = "Hello, Jarvis RK 800 is online and ready." if lang == "en" else "أهلاً بك، جارفيس جاهز للعمل الآن."
        btn.set_sensitive(False)
        self._tts_test_row.set_subtitle("Synthesizing preview…")

        def worker() -> None:
            ok = False
            try:
                sp = tts.Speaker(self.cfg)
                ok = sp.say(sample, lang)
            except Exception:
                ok = False
            if not self._closed:
                def _done() -> bool:
                    self._tts_test_row.set_subtitle("✓ Voice preview played" if ok else "Preview skipped or provider unavailable")
                    btn.set_sensitive(True)
                    return False
                GLib.idle_add(_done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_stt_test(self, btn) -> None:
        self._collect_into_cfg()
        lang = "en" if self._lang_en.get_active() else "ar"
        btn.set_sensitive(False)
        self._stt_test_row.set_subtitle("Recording 3 seconds… speak now.")

        def worker() -> None:
            msg = "No microphone detected"
            try:
                audio, _stats = capture.record_fixed(3.0)
                res = stt.transcribe(
                    audio,
                    model_name=self.cfg["voice"].get("stt_model", "small"),
                    threads=int(self.cfg["voice"].get("stt_threads", 4)),
                    compute=self.cfg["voice"].get("stt_compute", "int8"),
                    language=lang,
                    provider=str(self.cfg["voice"].get("stt_provider", "local")),
                )
                txt = (res.get("text") or "").strip()
                msg = f"✓ Heard: “{txt}”" if txt else "No speech detected (mic works or silent)."
            except Exception as exc:
                msg = f"Mic check skipped: {exc}"
            if not self._closed:
                def _done() -> bool:
                    self._stt_test_row.set_subtitle(msg[:120])
                    btn.set_sensitive(True)
                    return False
                GLib.idle_add(_done)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Step 4: Desktop Control & Obsidian Mind
    # ------------------------------------------------------------------
    def _build_desktop_page(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        d_group = Adw.PreferencesGroup(
            title="Visual Desktop Control Engine",
            description="Accelerated GNOME Wayland control via in-process D-Bus &amp; persistent inputd.",
        )
        self._desk_ids = ["tine", "deskdive"]
        self._desk_row = Adw.ComboRow(title="Active engine")
        self._desk_row.set_model(Gtk.StringList.new([
            "Tine (Zero-Popup Wayland + Visual AI Cursor)",
            "DeskDive (MCP ScreenCast + Fast Cached Envelope)",
        ]))
        cur_e = str(self.cfg.get("app", {}).get("desktop_engine") or "tine")
        self._desk_row.set_selected(self._desk_ids.index(cur_e) if cur_e in self._desk_ids else 0)
        d_group.add(self._desk_row)

        self._tine_status_row = Adw.ActionRow(title="Tine status", subtitle="Checking…")
        t_inst = Gtk.Button(label="Install / Repair", valign=Gtk.Align.CENTER)
        t_inst.add_css_class("glass-pill")
        t_inst.add_css_class("glass-pill-sm")
        t_inst.connect("clicked", lambda _b: self._install_engine("tine", self._tine_status_row))
        self._tine_status_row.add_suffix(t_inst)
        d_group.add(self._tine_status_row)

        self._dd_status_row = Adw.ActionRow(title="DeskDive status", subtitle="Checking…")
        d_inst = Gtk.Button(label="Install / Repair", valign=Gtk.Align.CENTER)
        d_inst.add_css_class("glass-pill")
        d_inst.add_css_class("glass-pill-sm")
        d_inst.connect("clicked", lambda _b: self._install_engine("deskdive", self._dd_status_row))
        self._dd_status_row.add_suffix(d_inst)
        d_group.add(self._dd_status_row)
        box.append(d_group)

        o_group = Adw.PreferencesGroup(
            title="Obsidian Mind (Visual Graph Brain)",
            description="Scaffold a ready-to-use color-coded Obsidian Graph View vault (never overwrites existing notes).",
        )
        default_vault = str(self.cfg.get("obsidian", {}).get("vault_path") or "~/Documents/Obsidian Vault")
        self._vault_row = Adw.EntryRow(title="Obsidian Vault folder")
        self._vault_row.set_text(default_vault)
        o_group.add(self._vault_row)

        self._vault_init_row = Adw.ActionRow(title="Obsidian Mind template", subtitle="Ready to initialize")
        v_btn = Gtk.Button(label="Initialize Vault", valign=Gtk.Align.CENTER)
        v_btn.add_css_class("suggested-action")
        v_btn.add_css_class("glass-pill")
        v_btn.add_css_class("glass-pill-sm")
        v_btn.connect("clicked", self._on_init_vault)
        self._vault_init_row.add_suffix(v_btn)
        o_group.add(self._vault_init_row)
        box.append(o_group)

        self._stack.add_named(self._wrap_page(box), "desktop")

    def _refresh_desktop_status(self) -> None:
        def worker() -> None:
            st = desktop_engines.get_engines_status(self.cfg)
            t_txt = ("✓ Ready · " if st["tine"]["ready"] else "Needs setup · ") + st["tine"]["summary"]
            d_txt = ("✓ Ready · " if st["deskdive"]["ready"] else "Needs setup · ") + st["deskdive"]["summary"]
            if not self._closed:
                def _apply() -> bool:
                    self._tine_status_row.set_subtitle(t_txt)
                    self._dd_status_row.set_subtitle(d_txt)
                    return False
                GLib.idle_add(_apply)

        threading.Thread(target=worker, daemon=True).start()

    def _install_engine(self, engine: str, row: Adw.ActionRow) -> None:
        row.set_subtitle(f"Installing {engine}…")

        def worker() -> None:
            res = desktop_engines.install_engine(
                engine,
                progress_cb=lambda msg, _pct=0: GLib.idle_add(lambda t=msg: row.set_subtitle(t) or False),
            )
            if not self._closed:
                GLib.idle_add(lambda: row.set_subtitle(str(res.get("message") or "Done.")) or False)
                self._refresh_desktop_status()

        threading.Thread(target=worker, daemon=True).start()

    def _on_init_vault(self, _btn) -> None:
        vp = Path(self._vault_row.get_text().strip() or (Path.home() / "Documents" / "Obsidian Vault"))
        ok, msg = init_obsidian_mind_vault(vp)
        self._vault_init_row.set_subtitle(("✓ " if ok else "✗ ") + msg)

    # ------------------------------------------------------------------
    # Step 5: Summary & Launch
    # ------------------------------------------------------------------
    def _build_done_page(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_valign(Gtk.Align.CENTER)

        title = Gtk.Label(label="All Set — Ready to Launch", css_classes=["title-1"], halign=Gtk.Align.CENTER)
        sub = Gtk.Label(
            label="Jarvis RK 800 will seed your sanitized SOUL &amp; Memory files\nwithout touching any existing personal notes.",
            justify=Gtk.Justification.CENTER,
            css_classes=["dim-label"],
        )
        box.append(title)
        box.append(sub)

        self._summary_group = Adw.PreferencesGroup(title="Configuration Summary")
        self._sum_rows: dict[str, Adw.ActionRow] = {}
        for key, lbl in (
            ("user", "Identity &amp; Languages"),
            ("brain", "Primary Brain"),
            ("laya", "Laya Decision Engine"),
            ("voice", "Voice &amp; STT"),
            ("desktop", "Desktop Control &amp; Obsidian"),
        ):
            r = Adw.ActionRow(title=lbl, subtitle="—")
            self._summary_group.add(r)
            self._sum_rows[key] = r
        box.append(self._summary_group)

        self._stack.add_named(self._wrap_page(box), "done")

    def _collect_into_cfg(self) -> None:
        self.cfg.setdefault("app", {})["user_name"] = self._name_row.get_text().strip() or "User"
        langs = []
        if self._lang_en.get_active():
            langs.append("en")
        if self._lang_ar.get_active():
            langs.append("ar")
        if not langs:
            langs = ["en"]
        self.cfg.setdefault("voice", {})["languages"] = langs
        self.cfg["voice"]["default_language"] = langs[0]
        self.cfg.setdefault("orb", {})["style"] = self._orb_styles[self._orb_row.get_selected()]

        self.cfg.setdefault("brain", {})["primary"] = self._brain_ids[self._brain_row.get_selected()]
        self.cfg.setdefault("local", {})["url"] = self._ollama_url_row.get_text().strip() or "http://127.0.0.1:11434"
        self.cfg["local"]["model"] = self._ollama_model_row.get_text().strip() or "qwen3-vl:4b"

        self.cfg.setdefault("decision", {})["enabled"] = bool(self._laya_switch.get_active())
        self.cfg["decision"]["device"] = self._laya_devs[self._laya_dev_row.get_selected()]

        self.cfg["voice"]["tts_provider"] = self._tts_ids[self._tts_row.get_selected()]
        self.cfg["voice"]["stt_provider"] = self._stt_ids[self._stt_row.get_selected()]
        self.cfg["voice"]["speak"] = bool(self._speak_switch.get_active())

        self.cfg["app"]["desktop_engine"] = self._desk_ids[self._desk_row.get_selected()]
        self.cfg.setdefault("obsidian", {})["vault_path"] = self._vault_row.get_text().strip()

    def _update_summary(self) -> None:
        app = self.cfg.get("app", {})
        voice = self.cfg.get("voice", {})
        dec = self.cfg.get("decision", {})
        obs = self.cfg.get("obsidian", {})
        self._sum_rows["user"].set_subtitle(f"{app.get('user_name')} · {', '.join(voice.get('languages') or ['en'])}")
        self._sum_rows["brain"].set_subtitle(f"{self.cfg['brain'].get('primary')} · Ollama: {self.cfg['local'].get('model')}")
        self._sum_rows["laya"].set_subtitle(f"{'Enabled' if dec.get('enabled') else 'Off'} · device={dec.get('device')}")
        self._sum_rows["voice"].set_subtitle(f"TTS={voice.get('tts_provider')} · STT={voice.get('stt_provider')}")
        self._sum_rows["desktop"].set_subtitle(f"Engine={app.get('desktop_engine')} · Vault={obs.get('vault_path') or 'default'}")

    def _on_finish(self, _btn) -> None:
        self._collect_into_cfg()
        self.cfg.setdefault("app", {})["setup_complete"] = True
        rkconfig.save(self.cfg)

        _save_optional_keys({
            "GEMINI_API_KEY": self._key_gemini.get_text(),
            "GROQ_API_KEY": self._key_groq.get_text(),
            "OPENROUTER_API_KEY": self._key_openrouter.get_text(),
        })

        # Seed SOUL.md and MEMORY.md from sanitized templates if not present
        Memory(user_name=str(self.cfg["app"].get("user_name") or "User"))

        paths.ensure_dirs()
        (paths.DATA_DIR / "wizard.json").write_text('{"done": true}\n', encoding="utf-8")
        try:
            self.on_done(self.cfg)
        except Exception:
            pass
        self.close()
