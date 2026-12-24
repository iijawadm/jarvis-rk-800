"""Structured action log with redaction and rotation.

Never logs audio, screenshots or full private conversations by default.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

MAX_BYTES = 5 * 1024 * 1024
KEEP = 3

_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{12,}"), "sk-***"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "ghp_***"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"), "xox-***"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer ***"),
    (re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"), r"\1=***"),
    (re.compile(r"ses_[A-Za-z0-9]{6,}"), "ses_***"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"/home/[A-Za-z0-9._-]+"), "~"),
]


def redact(text: str) -> str:
    out = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


class ActionLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, action: str, *, category: str = "system", params: dict | None = None,
              result: str = "ok", error: str | None = None, source: str | None = None,
              verified: str | None = None) -> None:
        rec = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "category": category,
            "params": redact_obj(params or {}),
            "result": result,
        }
        if error:
            rec["error"] = redact(error)
        if source:
            rec["source"] = source
        if verified:
            rec["verified"] = verified
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            self._rotate_if_needed()
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size < MAX_BYTES:
                return
        except FileNotFoundError:
            return
        for i in range(KEEP - 1, 0, -1):
            src = self.path.with_suffix(f".{i}.jsonl")
            dst = self.path.with_suffix(f".{i + 1}.jsonl")
            if src.exists():
                src.replace(dst)
        self.path.replace(self.path.with_suffix(".1.jsonl"))


def tail(path: Path, n: int = 20) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
