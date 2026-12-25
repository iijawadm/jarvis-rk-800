"""CLI & GUI entry point for Jarvis Skydive."""
from __future__ import annotations

import argparse
import json
import sys

from . import agent


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="jarvis-skydive", description="Ultra-fast GNOME Wayland Skydive Companion")
    p.add_argument("--version", "-v", action="store_true", help="Print version and exit")
    p.add_argument("--run", dest="goal", help="Execute a single goal headlessly and print JSON result")
    p.add_argument("--mode", choices=["cloud", "omni", "local"], default="cloud", help="Vision brain: cloud (0 VRAM), omni (Qwen2.5-Omni-3B AR audio+vision), or local (qwen3-vl:2b)")
    p.add_argument("--max-steps", type=int, default=5)
    p.add_argument("--allow-confirm", action="store_true", help="Bypass Laya high-risk confirmation gate for this run")
    p.add_argument("--speak", action="store_true", help="Speak the final reply via Google Gemini TTS")
    args = p.parse_args(argv)

    if args.version:
        print(f"Jarvis Skydive {agent.SKYDIVE_VERSION} (Apache-2.0)")
        return 0

    if args.goal:
        res = agent.run_task(
            args.goal,
            mode=args.mode,
            max_steps=args.max_steps,
            allow_confirm=args.allow_confirm,
            on_status=lambda s: print(f"[skydive] {s}", file=sys.stderr, flush=True),
        )
        if args.speak and res.get("reply"):
            agent.speak_text(str(res["reply"]))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    from .ui import launch_gui

    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
