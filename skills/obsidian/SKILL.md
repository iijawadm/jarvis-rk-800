---
name: obsidian
description: Manage the user's Obsidian Vault (`$OBSIDIAN_VAULT/Jarvis Brain/`, default `~/Documents/Obsidian Vault/Jarvis Brain/`) as an interlinked visual Graph View brain via `obsidian-brain` MCP.
---

# Obsidian Visual Brain Hub

Configure `OBSIDIAN_VAULT` (or `[obsidian].vault_path` in `~/.config/jarvis-rk-800/config.toml`) to point to your vault. Use the Setup Wizard to initialize the starter Graph View template safely.

## Graph Memory Tools (`obsidian-brain` MCP)
- **Save learnings/milestones/decisions:** `brain_remember(title, content, category, links, tags)` — ALWAYS attach 2-5 `links` to existing note titles so Graph View stays densely connected (zero orphan nodes!) and tag with `#architecture`, `#skill`, `#project`, `#preference`, `#memory`, or `#daily`.
- **Recall before asking:** `brain_search(query)` and `brain_read(note)`.
- **Stats & sync:** `brain_graph_stats()` and `brain_sync_claudemem()`.
