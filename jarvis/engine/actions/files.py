"""File search confined to a small, explicit set of user directories."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOTS = [Path.home() / "Documents", Path.home() / "Downloads", Path.home() / "Desktop"]
MAX_RESULTS = 25
MAX_DEPTH = 5
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".cache", ".venv", "venv"}


def search(query: str, limit: int = MAX_RESULTS) -> tuple[bool, str, list[Path]]:
    q = query.strip().lower()
    if len(q) < 2:
        return False, "That search term is too short.", []

    hits: list[tuple[int, Path]] = []
    for root in ROOTS:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            if len(cur.parts) - base_depth >= MAX_DEPTH:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                low = name.lower()
                if q in low:
                    score = 0 if low == q else (1 if low.startswith(q) else 2)
                    hits.append((score, cur / name))
                    if len(hits) > 500:
                        break
            if len(hits) > 500:
                break

    if not hits:
        return False, f"No files matching “{query}” in Documents, Downloads or Desktop.", []

    hits.sort(key=lambda x: (x[0], len(x[1].parts), x[1].name.lower()))
    found = [p for _, p in hits[:limit]]
    preview = ", ".join(p.name for p in found[:3])
    more = f" and {len(found) - 3} more" if len(found) > 3 else ""
    return True, f"Found {len(found)}: {preview}{more}.", found


def open_path(path: Path) -> tuple[bool, str]:
    if not Path(path).exists():
        return False, f"{path} no longer exists."
    try:
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        return True, f"Opened {Path(path).name}."
    except OSError as exc:
        return False, f"Could not open it: {exc}"


def open_url(url: str) -> tuple[bool, str]:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        return True, "Opened it in your browser."
    except OSError as exc:
        return False, f"Could not open the link: {exc}"
