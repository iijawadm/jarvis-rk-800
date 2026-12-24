"""Zero-dependency client for the Jarvis Desktop Virtual AI Cursor overlay.

Fire-and-forget Unix datagram IPC (<0.2 ms, never blocks, never imports GTK).
Allows Jarvis engine, `jarvis-desktop` MCP, and `browse` visual wrapper to show
purely visual pointer cues anywhere on the GNOME desktop without touching the
user's real hardware mouse.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

from .. import paths


def socket_path() -> Path:
    return paths.runtime_dir() / "vcursor.sock"


def send(payload: dict) -> bool:
    sock_p = socket_path()
    if not sock_p.exists():
        return False
    try:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            s.sendto(raw, str(sock_p))
        return True
    except OSError:
        return False


def point(
    x: int,
    y: int,
    label: str = "Looking here",
    *,
    mode: str = "look",
    ripple: bool = False,
    ttl_ms: int = 5500,
) -> bool:
    return send({
        "cmd": "point",
        "x": int(x),
        "y": int(y),
        "label": str(label or "Looking here")[:48],
        "mode": str(mode or "look").lower(),
        "ripple": bool(ripple),
        "ttl_ms": max(1200, min(15000, int(ttl_ms))),
    })


def hide() -> bool:
    return send({"cmd": "hide"})
