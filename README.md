<div align="center">

<img src="assets/icon/jarvis-rk-800-256.png" width="112" alt="Jarvis RK 800 Icon" />

# Jarvis RK 800

**Bilingual (English & Arabic) Linux AI Desktop Companion — powered by Laya System-1 Decision Model, OpenCode, Local Ollama, Accelerated Tine & DeskDive, Obsidian Mind, and a GTK4 / Libadwaita Fluid Glass Setup Wizard.**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v5.1.0-0ea5e9.svg)](https://github.com/iijawadm/jarvis-rk-800/releases/tag/v5.1.0)
[![Linux AppImage](https://img.shields.io/badge/Linux-AppImage-10b981.svg)](https://github.com/iijawadm/jarvis-rk-800/releases/tag/v5.1.0)
[![GTK4 + Libadwaita](https://img.shields.io/badge/UI-GTK4%20%2F%20Libadwaita-38bdf8.svg)](jarvis/ui)
[![Laya System-1](https://img.shields.io/badge/Decision%20Model-Laya%20Multilingual-f59e0b.svg)](jarvis/engine/laya_decision.py)

[Download `.AppImage`](https://github.com/iijawadm/jarvis-rk-800/releases/tag/v5.1.0) · [Jarvis Brain & Prompts](brain/PROMPTS.md) · [Obsidian Mind Template](brain/obsidian-vault-template) · [Skills](skills) · [Benchmarks](#-desktop-control-speed-benchmarks)

</div>

---

## Screenshots

<table>
  <tr>
    <td width="50%"><strong>5-Step Setup Wizard — Identity &amp; Languages</strong><br /><img src="docs/screenshots/setup-wizard.png" alt="Setup Wizard Welcome" /></td>
    <td width="50%"><strong>Setup Wizard — AI Brain &amp; Laya System-1</strong><br /><img src="docs/screenshots/setup-wizard-laya.png" alt="Setup Wizard Laya" /></td>
  </tr>
  <tr>
    <td width="50%"><strong>Fluid Glass Voice Hub &amp; OpenCode Sync</strong><br /><img src="docs/screenshots/voice-hub.png" alt="Jarvis Voice Hub" /></td>
    <td width="50%"><strong>Desktop Control — Tine &amp; DeskDive Switcher</strong><br /><img src="docs/screenshots/settings-controls.png" alt="Tine and DeskDive Controls" /></td>
  </tr>
</table>

---

## Architecture

```mermaid
flowchart LR
    U["Voice (PipeWire / Whisper)\nor Typed / IPC Input"] --> D["Deterministic Fast-Path\n(stop / pause / mute / volume)"]
    D --> L["Laya System-1 Decision Model\n(convaiinnovations/laya, multilingual)\nRoute · Brain Tier · High-Risk Gate"]
    L -->|High-Risk noul >= threshold| S["safety.Confirmer\nAsk Before Acting"]
    L -->|Safe & Routed| R{"Three-Tier AI Brain"}
    R --> OC["OpenCode Free Pool\n(Primary Agentic Brain)"]
    R --> FL["Free-LLM Auto Router\n(Fast Fallback)"]
    R --> OL["Local Ollama\n(Offline qwen3-vl:4b + Tools)"]
    OC & FL & OL --> DT["Accelerated Desktop Engines\nTine (Gio D-Bus + inputd)\nDeskDive (Cached Envelope)"]
    OC & FL & OL --> OB["Obsidian Mind\n(Interlinked Graph View Vault)"]
    OC & FL & OL --> TTS["Studio Voice Output\n(Edge Zero-Key / Voicebox / Gemini / Piper)"]
```

---

## Key Features

### 1. Laya System-1 Decision Engine (`jarvis/engine/laya_decision.py`)
Integrates **`convaiinnovations/laya`** (`subfolder="multilingual"`, Apache-2.0) as a fast, non-autoregressive System-1 decision layer ahead of generative LLM execution:
- **Single parallel forward pass** evaluates three typed decisions simultaneously:
  - `route` (`choice`): `chat`, `open_app`, `see_screen`, `desktop_action`, `browser_action`, `obsidian_memory`, `system_control`, `coding_task`.
  - `brain_tier` (`choice`): `fast_local`, `opencode_fast`, `opencode_deep`.
  - `high_risk` (`noul`): calibrated probability gating destructive commands (deleting files, shutting down/rebooting, formatting disks, uninstalling packages) through `safety.Confirmer`.
- **VRAM-safe auto device guard:** Checks `torch.cuda.mem_get_info()` and selects CUDA only when `>= 1800 MB` VRAM is free; otherwise runs cleanly on CPU with zero CUDA OOM crashes.
- **Offline-first & non-blocking:** Loads cached local HuggingFace snapshots on a background warm-up thread and falls back gracefully to a 0 ms regex heuristic when `laya` or weights are absent.
- **Measured accuracy (bilingual EN + AR, 16-case suite):** **16/16 (100%) routing accuracy** · **16/16 (100%) high-risk safety recall** · **~280–350 ms/decision on CPU** (no GPU contention).

### 2. Super-Fast Tine & DeskDive Desktop Control
Both GNOME Wayland engines were profiled and accelerated to remove cold Python subprocesses, redundant screenshots, disk PNG round-trips, and blocking cursor D-Bus calls:

| Engine | Operation | Before (median / mean) | After (median / mean) | Speedup |
|---|---|---:|---:|---:|
| **Tine** | `observe_plus_jpeg` (capture + 960×540 JPEG) | 489.3 ms / 496.7 ms | **202.7 ms / 203.5 ms** | **2.4× faster** |
| **Tine** | `focused_window` | 158.0 ms / 155.5 ms | **0.8 ms / 0.9 ms** | **197× faster** |
| **Tine** | `move_inputd` (Unix socket IPC) | ~250 ms (cold CLI) | **0.2 ms / 0.3 ms** | **800×+ faster IPC** |
| **DeskDive** | `observe_plus_jpeg` | 93.4 ms / 102.8 ms | **63.2 ms / 68.9 ms** | **1.5× faster** |
| **DeskDive** | `act_move` (cached `envelope.seq`) | 31.3 ms / 112.8 ms | **0.8 ms / 42.6 ms** | **39× median speedup** |

Key optimizations:
- **Tine:** In-process cached `Gio` D-Bus calls (`org.cua.WinRects` / `org.gnome.OCRScreenshot`), direct RAM PNG capture (zero temp file I/O), non-blocking coalesced visual cursor queue, direct Unix socket IPC to `tine-inputd` (with `batch` action support and 35 ms click settle).
- **DeskDive:** Cached `envelope.seq` in `DeskDiveLiveClient` skips redundant full-screen `desktop_observe` calls on every action (re-observes automatically on error/mismatch), bundled fast `jarvis/engine/deskdive_wayland_bridge.py` (`20 fps` PipeWire cap, deduplicated `/dev/shm` writes, cached `ecodes`, `5 ms/char` typing), multi-action VLM batching, and `optimize=False` JPEG encoding.

Reproduce anytime with:
```bash
python3 tools/bench_desktop_engines.py --runs 5 --engine both
```

### 3. Jarvis's Complete Brain, Personality Prompts & Skills
Zero personal memories or private data are included — everything is clean, templated with `{{USER_NAME}}`, and ready for any user:
- [`brain/SOUL.md`](brain/SOUL.md) — Complete character bible & bilingual (Arabic + English) natural speaking style.
- [`brain/PROMPTS.md`](brain/PROMPTS.md) — Every system prompt powering Jarvis (Voice Companion, Voice Mediator Relay & Summarizer, Live Phone Call Persona, OpenCode Tine & DeskDive Visual Agent Prompts, VLM Loop Prompt, and Laya Decision Schema).
- [`brain/MEMORY.template.md`](brain/MEMORY.template.md) — Clean blank long-term memory template seeded locally (`chmod 0600`) on first run.
- [`brain/obsidian-vault-template/`](brain/obsidian-vault-template/) — Color-coded **Obsidian Mind** Graph View vault scaffold (`00 - Jarvis Brain MOC.md`, Architecture, ADR-001 Laya, Projects, Learnings, Preferences, Daily + `.obsidian/graph.json`).
- [`skills/`](skills/) — Portable agent skill specs (`jarvis`, `obsidian`, `deskdive`, `browser`, `telegram-media`).

### 4. Interactive 5-Step Setup Wizard
Runs automatically on first launch (`app.setup_complete = false`), or anytime via **Settings → Run Setup Wizard** or `--setup`:
1. **Identity & Languages:** Preferred name, English / Arabic / Bilingual, EMO Robot Face vs Liquid Glass Sphere.
2. **AI Brain & Laya:** Primary brain (`OpenCode Free Pool`, `Free-LLM Auto Router`, `Local Ollama`), Ollama endpoint, **Laya Decision Engine** status + 1-click weight download, and optional private BYOK API keys (`chmod 0600` in `~/.config/jarvis-rk-800/secrets.env`).
3. **Voice & Mic:** Zero-key defaults (**Edge Neural TTS** + **local faster-whisper STT**), optional Voicebox/Gemini/Groq/Fish/Piper, skippable speaker & mic tests.
4. **Desktop Control & Obsidian Mind:** Tine vs DeskDive readiness + 1-click Install/Repair, plus 1-click **"Initialize Obsidian Mind Vault"** (never overwrites existing notes).
5. **Ready to Launch:** Saves `config.toml`, seeds local `soul.md` & `memory.md`, and launches Jarvis cleanly.

---

## Quick Start

### Option A — Linux `.AppImage` (Recommended)
1. Download **`Jarvis-RK800-x86_64.AppImage`** from [GitHub Releases (`v5.1.0`)](https://github.com/iijawadm/jarvis-rk-800/releases/tag/v5.1.0).
2. Make it executable and launch:
   ```bash
   chmod +x Jarvis-RK800-x86_64.AppImage
   ./Jarvis-RK800-x86_64.AppImage
   ```
   *(If `libfuse2` is not installed on your distro, run with `--appimage-extract-and-run`.)*
3. CLI commands supported inside the AppImage:
   ```bash
   ./Jarvis-RK800-x86_64.AppImage --setup     # Launch 5-step Setup Wizard
   ./Jarvis-RK800-x86_64.AppImage engine      # Run background engine in foreground
   ./Jarvis-RK800-x86_64.AppImage --version   # Print version & license
   ```

> **Note:** The lean `.AppImage` (~5.6 MB) uses your host system's GTK4 / Libadwaita (`PyGObject`) bindings. Optional heavy ML dependencies (PyTorch / Laya / faster-whisper) can be installed via `pip install -e ".[laya,voice]"` or enabled from the Setup Wizard.

### Option B — Install From Source
```bash
git clone https://github.com/iijawadm/jarvis-rk-800.git
cd jarvis-rk-800
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e ".[laya,voice,dev]"
cp config.example.toml ~/.config/jarvis-rk-800/config.toml
./bin/jarvis-rk-800 setup
```

### Build the `.AppImage` Yourself
```bash
./packaging/build_appimage.sh
# Produces dist/Jarvis-RK800-x86_64.AppImage (+ .sha256)
```

---

## Privacy & Security

This public repository contains **zero personal data**:
- No personal memories, conversations, API keys, tokens, LAN/mesh IPs, or personal user identifiers.
- Runtime state lives strictly inside your local XDG directories (`~/.config/jarvis-rk-800/`, `~/.local/share/jarvis-rk-800/` with `chmod 0600`).
- Optional API keys are stored only in `~/.config/jarvis-rk-800/secrets.env` (`chmod 0600`).
- Destructive requests are gated by both **Laya System-1 `high_risk` scoring** and `safety.Confirmer`.

---

## License

Licensed under the **Apache License, Version 2.0** — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
