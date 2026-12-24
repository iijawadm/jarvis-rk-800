---
name: deskdive
description: Install DeskDive, check desktop and model readiness, and wire DeskDive MCP tools into OpenCode, Claude Code, Codex, or Cursor without overwriting existing provider settings.
---

# DeskDive Setup & MCP Integration

- **Install Linux/macOS:** `curl -fsSL https://raw.githubusercontent.com/lymvista/DeskDive/main/scripts/install.sh | sh`
- **Check readiness:** `deskdive doctor --json`
- **Print MCP snippet:** `deskdive mcp --print-config`
- **Fast Wayland bridge:** Jarvis RK 800 bundles `jarvis/engine/deskdive_wayland_bridge.py` (20 FPS PipeWire + cached `/dev/shm` writes + 5 ms/char typing) and caches `envelope.seq` in `DeskDiveLiveClient` to avoid redundant full-screen observations on every action.
