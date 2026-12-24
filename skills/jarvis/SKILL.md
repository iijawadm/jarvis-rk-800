---
name: jarvis
description: Control the user's Linux GNOME Wayland desktop, live screen vision, fuzzy app launching, sending media to Telegram, volume/media/lock/clipboard, system status (CPU/RAM/disk/network), briefings, and quick memory MCP.
---

# Jarvis Desktop, System & Briefing Hub

Unified router for Linux GNOME Wayland workstations powered by **Jarvis RK 800** (`jarvis-desktop` MCP + Tine / DeskDive).

## Quick Routing
- **Open any app (English/Arabic/Flatpak/typos)** -> Call `desktop_open_app(name)` first (fallback: `desktop_list_apps(query)`).
- **See live screen / send screenshot** -> `desktop_see(question, grid=false)`, `desktop_screenshot(grid=true)`, or `desktop_send_telegram_screen(caption)`.
- **Send media/files to Telegram (when configured)** -> `desktop_send_telegram_photo`, `desktop_send_telegram_video`, or `desktop_send_telegram_media` (see `telegram-media` skill).
- **Mouse / keyboard on Wayland** -> Prefer the active engine configured in `config.toml` (`tine` zero-popup Wayland + visual cursor or `deskdive` MCP ScreenCast + `/dev/uinput`). Always re-check the screen after acting.
- **Persistent visual memory** -> Prefer `obsidian` skill (`obsidian-brain` MCP).
- **System-1 routing & safety** -> Laya Decision Engine (`convaiinnovations/laya`, multilingual) gates destructive actions via confirmation before execution.
