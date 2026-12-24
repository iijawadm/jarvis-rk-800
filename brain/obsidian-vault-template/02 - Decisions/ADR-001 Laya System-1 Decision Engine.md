---
title: ADR-001 Laya System-1 Decision Engine
tags:
  - architecture
  - decision
---

# ADR-001: Laya System-1 Decision Engine

Related: [[Jarvis Brain MOC]] · [[Jarvis RK 800 System Architecture]] · [[Learnings Index]]

## Context
Routing every spoken command directly to a generative LLM wastes latency and lacks calibrated safety risk probabilities before running system/desktop tools.

## Decision
Integrate `convaiinnovations/laya` (`subfolder="multilingual"`, Apache-2.0) as a non-autoregressive System-1 decision layer ahead of LLM execution, with:
- Smart VRAM guard (`auto` uses CUDA only when >= 1.8 GB free VRAM is available; otherwise CPU).
- Offline-first HuggingFace snapshot loading & background pre-warming.
- Structured dict state `{"request": text}` and crisp bilingual criteria (verified 16/16 route accuracy and 16/16 risk recall on EN + AR).
- Graceful regex heuristic fallback whenever weights or the optional `laya` package are absent.
