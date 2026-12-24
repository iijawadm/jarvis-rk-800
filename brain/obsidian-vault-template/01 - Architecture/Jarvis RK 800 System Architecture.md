---
title: Jarvis RK 800 System Architecture
tags:
  - architecture
---

# Jarvis RK 800 System Architecture

Connected to [[Jarvis Brain MOC]] and [[ADR-001 Laya System-1 Decision Engine]].

## Pipeline
1. **Input:** Bilingual voice (PipeWire + faster-whisper / Groq Whisper) or typed IPC/UI command.
2. **Deterministic Fast-Path:** Instant 0 ms local transport controls (`stop`, `pause`, `resume`, `mute`, `volume`).
3. **System-1 Decision Engine (Laya):** Single parallel forward pass computing:
   - `route` (8 intents across English & Arabic)
   - `brain_tier` (`fast_local`, `opencode_fast`, `opencode_deep`)
   - `high_risk` (`noul` probability gating destructive requests via `safety.Confirmer`)
4. **Three-Tier AI Brain:**
   - OpenCode free model pool
   - Free-LLM Auto Router (`auto:fast`)
   - Local Ollama offline fallback (`qwen3-vl:4b` with native tool calling)
5. **Accelerated Desktop Control:**
   - **Tine:** In-process Gio D-Bus capture + warm `tine-inputd` Unix socket (`<1 ms` IPC)
   - **DeskDive:** Persistent warm MCP ScreenCast + cached envelope (skips redundant screenshots!)
6. **Memory:** Local `memory.md` + `soul.md` + **Obsidian Mind** (`obsidian-brain` MCP).
