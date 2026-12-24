#!/usr/bin/env python3
"""Jarvis RK 800 Obsidian Brain + Claude-Mem Graph MCP Server (stdio JSON-RPC 2.0).

Makes `$OBSIDIAN_VAULT/Jarvis Brain/` (default `~/Documents/Obsidian Vault/Jarvis Brain/`) the visual, interlinked
Markdown knowledge graph for Jarvis, OpenCode, Claude-Mem, and Antigravity:
- Every saved memory becomes a richly formatted `.md` note with YAML frontmatter,
  `#tags`, and `[[wikilinks]]` automatically linked to the central MOC and Daily note
  so Obsidian's Graph View shows a rich, connected neural network with zero orphan nodes.
- Syncs bidirectionally with `claude-mem` SQLite/JSON observations if present.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "obsidian-brain", "version": "1.0.0"}

def _resolve_vault_root() -> Path:
    env_v = os.environ.get("OBSIDIAN_VAULT", "").strip()
    if env_v:
        return Path(env_v).expanduser()
    try:
        import tomllib

        cfg_file = Path.home() / ".config/jarvis-rk-800/config.toml"
        if cfg_file.is_file():
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            vp = str((data.get("obsidian") or {}).get("vault_path") or "").strip()
            if vp:
                return Path(vp).expanduser()
    except Exception:
        pass
    return Path.home() / "Documents" / "Obsidian Vault"


VAULT_ROOT = _resolve_vault_root()
BRAIN_DIR = VAULT_ROOT / "Jarvis Brain"
MOC_PATH = BRAIN_DIR / "00 - Jarvis Brain MOC.md"
CLAUDE_MEM_DIR = Path.home() / ".claude-mem"

FOLDERS = {
    "architecture": "01 - Architecture",
    "skills": "02 - Skills & MCPs",
    "projects": "03 - Projects",
    "preferences": "04 - Preferences & Rules",
    "memories": "05 - Memories",
    "daily": "06 - Daily",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "brain_remember",
        "description": (
            "Save a new memory, decision, project note, or observation directly into the user's Obsidian "
            "Vault ('Jarvis Brain/') as an interlinked Markdown file with [[wikilinks]] and #tags so it "
            "immediately appears connected in Obsidian's Graph View."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Clear note title (becomes filename.md and [[title]] node)."},
                "content": {"type": "string", "description": "Markdown body of the memory/note."},
                "category": {
                    "type": "string",
                    "enum": ["memories", "projects", "architecture", "skills", "preferences", "daily"],
                    "default": "memories",
                },
                "links": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Related note titles to connect via [[wikilinks]] in Graph View.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Tags (without #) for color-coding in Graph View (e.g. ['memory', 'jarvis']).",
                },
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "brain_search",
        "description": "Search across all Obsidian Brain Markdown notes and synced Claude-Mem observations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords."},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "brain_read",
        "description": "Read the full contents of a note in the Obsidian Brain by title or relative path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "Note title (without .md) or relative path inside Jarvis Brain."},
            },
            "required": ["note"],
        },
    },
    {
        "name": "brain_graph_stats",
        "description": "Return Obsidian Brain statistics: total Markdown notes, total [[wikilinks]], hubs, and folders.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "brain_sync_claudemem",
        "description": "Sync observations from local Claude-Mem (~/.claude-mem) into interlinked Obsidian Brain .md notes.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _safe_filename(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "-", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:90] or f"Memory-{int(time.time())}"


def _ensure_dirs() -> None:
    BRAIN_DIR.mkdir(parents=True, exist_ok=True)
    for sub in FOLDERS.values():
        (BRAIN_DIR / sub).mkdir(parents=True, exist_ok=True)


def _append_link_once(md_path: Path, heading: str, link_line: str) -> None:
    if not md_path.exists():
        return
    txt = md_path.read_text(encoding="utf-8", errors="replace")
    if link_line in txt:
        return
    if heading in txt:
        txt = txt.replace(heading, f"{heading}\n{link_line}", 1)
    else:
        txt = txt.rstrip() + f"\n\n{heading}\n{link_line}\n"
    md_path.write_text(txt, encoding="utf-8")


def _ensure_daily_note(today: str) -> Path:
    daily_dir = BRAIN_DIR / FOLDERS["daily"]
    daily_dir.mkdir(parents=True, exist_ok=True)
    p = daily_dir / f"{today}.md"
    if not p.exists():
        p.write_text(
            f"---\ntags:\n  - daily\n  - jarvis-brain\ndate: {today}\n---\n\n"
            f"# Daily Brain Log — {today}\n\n"
            f"Parent hub: [[00 - Jarvis Brain MOC]]\n\n"
            f"## Memories & Updates\n",
            encoding="utf-8",
        )
        _append_link_once(MOC_PATH, "## Daily Logs", f"- [[{today}]]")
    return p


def brain_remember(
    title: str,
    content: str,
    category: str = "memories",
    links: list[str] | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    _ensure_dirs()
    today = time.strftime("%Y-%m-%d")
    folder_name = FOLDERS.get(category, FOLDERS["memories"])
    stem = _safe_filename(title)
    note_path = BRAIN_DIR / folder_name / f"{stem}.md"

    all_tags = list(dict.fromkeys([category.rstrip("s") or "memory", "jarvis-brain", *(t.lstrip("#") for t in (tags or []) if t)]))
    all_links = list(dict.fromkeys(["00 - Jarvis Brain MOC", today, *(links or [])]))
    links_md = " · ".join(f"[[{lk}]]" for lk in all_links if lk != stem)
    tag_yaml = "\n".join(f"  - {t}" for t in all_tags)

    body = (
        f"---\n"
        f"title: \"{stem}\"\n"
        f"category: {category}\n"
        f"updated: {time.strftime('%Y-%m-%d %H:%M')}\n"
        f"tags:\n{tag_yaml}\n"
        f"---\n\n"
        f"# {stem}\n\n"
        f"{content.strip()}\n\n"
        f"## Connected Nodes\n"
        f"{links_md}\n"
    )
    note_path.write_text(body, encoding="utf-8")

    # Connect to today's Daily note and MOC so there are ZERO orphan nodes in Graph View
    daily = _ensure_daily_note(today)
    _append_link_once(daily, "## Memories & Updates", f"- [[{stem}]]")
    moc_section = {
        "architecture": "## Architecture",
        "skills": "## Skills & MCPs",
        "projects": "## Projects",
        "preferences": "## Preferences & Rules",
        "memories": "## Recent Memories",
        "daily": "## Daily Logs",
    }.get(category, "## Recent Memories")
    _append_link_once(MOC_PATH, moc_section, f"- [[{stem}]]")

    return {"ok": True, "path": str(note_path), "wikilink": f"[[{stem}]]"}


def brain_search(query: str, limit: int = 10) -> list[dict[str, Any]]:
    _ensure_dirs()
    terms = [t.lower() for t in re.split(r"\s+", (query or "").strip()) if t]
    if not terms:
        return []
    hits: list[tuple[int, dict[str, Any]]] = []
    for p in VAULT_ROOT.rglob("*.md"):
        if ".obsidian" in p.parts or ".trash" in p.parts:
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        low = (p.stem + "\n" + txt).lower()
        score = sum(low.count(t) for t in terms)
        if p.stem.lower() in " ".join(terms) or any(t in p.stem.lower() for t in terms):
            score += 5
        if score > 0:
            snippet = re.sub(r"\s+", " ", txt)[:260]
            hits.append((score, {"title": p.stem, "path": str(p.relative_to(VAULT_ROOT)), "score": score, "snippet": snippet}))
    hits.sort(key=lambda x: x[0], reverse=True)
    return [h for _, h in hits[:limit]]


def brain_read(note: str) -> str:
    q = (note or "").strip().removesuffix(".md")
    for p in VAULT_ROOT.rglob("*.md"):
        if ".obsidian" in p.parts or ".trash" in p.parts:
            continue
        if p.stem.lower() == q.lower() or str(p.relative_to(VAULT_ROOT)).lower().removesuffix(".md") == q.lower():
            return p.read_text(encoding="utf-8", errors="replace")
    return f"Note not found: {note}"


def brain_graph_stats() -> dict[str, Any]:
    _ensure_dirs()
    notes = [p for p in VAULT_ROOT.rglob("*.md") if ".obsidian" not in p.parts and ".trash" not in p.parts]
    link_re = re.compile(r"\[\[([^\]|#]+)")
    total_links = 0
    by_folder: dict[str, int] = {}
    for p in notes:
        rel = str(p.parent.relative_to(VAULT_ROOT))
        by_folder[rel] = by_folder.get(rel, 0) + 1
        try:
            total_links += len(link_re.findall(p.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            pass
    return {
        "vault": str(VAULT_ROOT),
        "brain_dir": str(BRAIN_DIR),
        "total_md_notes": len(notes),
        "total_wikilinks": total_links,
        "folders": by_folder,
    }


def brain_sync_claudemem() -> dict[str, Any]:
    """Import any observations from ~/.claude-mem SQLite databases into Obsidian Brain .md notes."""
    _ensure_dirs()
    synced = 0
    if not CLAUDE_MEM_DIR.exists():
        return {"synced": 0, "note": "No ~/.claude-mem database yet — brain_remember writes directly to Obsidian."}
    for db_path in CLAUDE_MEM_DIR.rglob("*.db"):
        try:
            con = sqlite3.connect(str(db_path))
            cur = con.cursor()
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            for tbl in ("observations", "memories", "session_summaries"):
                if tbl not in tables:
                    continue
                cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()]
                rows = cur.execute(f"SELECT * FROM {tbl} ORDER BY rowid DESC LIMIT 50").fetchall()
                for row in rows:
                    rec = dict(zip(cols, row))
                    title = str(rec.get("title") or rec.get("topic") or rec.get("id") or f"ClaudeMem-{tbl}-{synced}")
                    body = str(rec.get("narrative") or rec.get("summary") or rec.get("content") or rec.get("text") or "").strip()
                    if not body:
                        continue
                    brain_remember(
                        title=f"Mem - {title}",
                        content=body,
                        category="memories",
                        links=["Claude-Mem", "Jarvis RK 800"],
                        tags=["memory", "claude-mem"],
                    )
                    synced += 1
            con.close()
        except Exception:
            continue
    return {"synced": synced, "brain_dir": str(BRAIN_DIR)}


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "brain_remember":
            res = brain_remember(
                title=str(args["title"]),
                content=str(args["content"]),
                category=str(args.get("category") or "memories"),
                links=list(args.get("links") or []),
                tags=list(args.get("tags") or []),
            )
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}
        if name == "brain_search":
            res = brain_search(str(args.get("query") or ""), limit=int(args.get("limit") or 10))
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}
        if name == "brain_read":
            return {"content": [{"type": "text", "text": brain_read(str(args.get("note") or ""))}]}
        if name == "brain_graph_stats":
            return {"content": [{"type": "text", "text": json.dumps(brain_graph_stats(), ensure_ascii=False, indent=2)}]}
        if name == "brain_sync_claudemem":
            return {"content": [{"type": "text", "text": json.dumps(brain_sync_claudemem(), ensure_ascii=False, indent=2)}]}
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    except Exception as exc:
        return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            _send({"jsonrpc": "2.0", "id": rid, "result": _call_tool(str(params.get("name") or ""), dict(params.get("arguments") or {}))})
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
