---
name: browser
description: Control the user's real browser visibly in the foreground via OpenCode Browse (`browse` MCP with automatic foreground focus and Virtual AI Cursor), falling back to headless tools only when requested.
---

# Visible Foreground Browser Control (`browse` MCP)

- For web searches, YouTube, news, prices, or interactive browsing, work visibly on the active browser tab via `jarvis.mcp_browse_visual` (`execute`, `tabs`, `status`, `browse_point`).
- Set `OPENCODE_BROWSER_ALLOW_FOREGROUND=1` and `OPENCODE_BROWSER_AGENT_WINDOW=current`.
- Use `handoff("Sign in to continue")` for logins, 2FA, CAPTCHAs, or payments.
- Use headless tools only when the user explicitly requests background QA or scraping.
