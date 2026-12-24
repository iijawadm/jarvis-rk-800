#!/usr/bin/env python3
"""Benchmark Tine and DeskDive latency inside Jarvis RK 800.

Measures median and mean milliseconds across repeated runs for:
- Tine: list_windows, observe (capture + JPEG encode), move/input round-trip
- DeskDive: observe, act (harmless cursor move)
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jarvis.engine.deskdive_bridge import DeskDiveLiveClient, _compress_for_vision  # noqa: E402


def _stats(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {"mean_ms": -1.0, "median_ms": -1.0, "min_ms": -1.0, "max_ms": -1.0}
    return {
        "mean_ms": round(statistics.mean(samples), 1),
        "median_ms": round(statistics.median(samples), 1),
        "min_ms": round(min(samples), 1),
        "max_ms": round(max(samples), 1),
    }


def bench_tine(runs: int = 5) -> dict[str, dict[str, float]]:
    client = DeskDiveLiveClient(engine="tine")
    if not client.available():
        return {"error": {"unavailable": 1.0}}
    out: dict[str, dict[str, float]] = {}

    # Warm once
    try:
        client.observe(max_size=(1280, 720))
    except Exception as exc:
        print(f"[tine] observe warmup failed: {exc}")
        return out

    obs_times: list[float] = []
    win_times: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        obs = client.observe(max_size=(1280, 720))
        _compress_for_vision(obs["png"])
        obs_times.append((time.perf_counter() - t0) * 1000.0)

        client._focused_win_ts = 0.0
        t1 = time.perf_counter()
        client._tine_focused_window()
        win_times.append((time.perf_counter() - t1) * 1000.0)

    out["observe_plus_jpeg"] = _stats(obs_times)
    out["focused_window"] = _stats(win_times)

    # Check if fast act / move is possible via inputd or CLI
    if hasattr(client, "_tine_send_inputd"):
        move_times: list[float] = []
        client._ensure_tine_inputd()
        for i in range(runs):
            t0 = time.perf_counter()
            ok = client._tine_send_inputd({"action": "move", "x": 400 + i * 2, "y": 300})
            if ok is not None:
                move_times.append((time.perf_counter() - t0) * 1000.0)
        if move_times:
            out["move_inputd"] = _stats(move_times)
    client.close()
    return out


def bench_deskdive(runs: int = 5) -> dict[str, dict[str, float]]:
    client = DeskDiveLiveClient(engine="deskdive")
    if not client.available():
        return {"error": {"unavailable": 1.0}}
    out: dict[str, dict[str, float]] = {}

    try:
        client.observe(max_size=(1280, 720))
    except Exception as exc:
        print(f"[deskdive] observe warmup failed (maybe portal prompt): {exc}")
        client.close()
        return out

    obs_times: list[float] = []
    act_times: list[float] = []
    for i in range(runs):
        t0 = time.perf_counter()
        obs = client.observe(max_size=(1280, 720))
        _compress_for_vision(obs["png"])
        obs_times.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        try:
            client.act({"move": {"target": {"point": {"x": 0.4 + 0.002 * i, "y": 0.4}}}})
            act_times.append((time.perf_counter() - t1) * 1000.0)
        except Exception as exc:
            print(f"[deskdive] act skipped: {exc}")
            break

    out["observe_plus_jpeg"] = _stats(obs_times)
    if act_times:
        out["act_move"] = _stats(act_times)
    client.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--engine", choices=("both", "tine", "deskdive"), default="both")
    args = ap.parse_args()

    import json

    report = {}
    if args.engine in ("both", "tine"):
        report["tine"] = bench_tine(args.runs)
    if args.engine in ("both", "deskdive"):
        report["deskdive"] = bench_deskdive(args.runs)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
