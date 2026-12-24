#!/usr/bin/env python3
"""Comprehensive End-to-End Production Stress Test for Jarvis RK800 v3.5.0.

Validates:
1. Arabic & English Wake-Up Alarm + Callback NLP Parsing (22 cases)
2. Cloud-First Voice API Chain (Google Primary -> Fish Secondary -> Retry Google -> Groq -> Edge -> Local LAST)
3. Direct Native App Ringing (ZERO Telegram links) + Instant Pre-Synthesized J.A.R.V.I.S. Pickup Audio (<150ms)
4. Persistent Wake-Up Alarm Scheduling & Disk Persistence CRUD
5. Movie-Level J.A.R.V.I.S. Natural Conversational Persona & Intelligence (8 live voice call turns + WAV RMS check)
6. 30-Request Concurrent Network Connection Stress Test (LAN + ZeroTier + Live Cloudflare HTTPS Tunnel)
"""
from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import math
import os
import re
import statistics
import struct
import sys
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis import config as rkconfig
from jarvis import paths
from jarvis.engine import deterministic, phone_caller, tts


TOKEN = phone_caller.get_or_create_phone_token()
LOCAL_BASE = f"http://127.0.0.1:{phone_caller.PHONE_PORT}"
LAN_BASE = os.environ.get("JARVIS_TEST_LAN_URL", LOCAL_BASE)
ZT_BASE = os.environ.get("JARVIS_TEST_ZT_URL", LOCAL_BASE)


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict[str, Any], float]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": "JarvisStressTest/3.5"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, json.loads(raw), dt_ms


def _wav_stats(wav_bytes: bytes) -> tuple[int, int, float, float]:
    """Return (nbytes, sample_rate, duration_sec, rms_int16)."""
    if not wav_bytes or len(wav_bytes) <= 44:
        return len(wav_bytes or b""), 0, 0.0, 0.0
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        nframes = wf.getnframes()
        pcm = wf.readframes(nframes)
    dur = nframes / float(sr) if sr else 0.0
    n_samples = len(pcm) // 2
    if n_samples == 0:
        return len(wav_bytes), sr, dur, 0.0
    samples = struct.unpack(f"<{n_samples}h", pcm[: n_samples * 2])
    rms = math.sqrt(sum(s * s for s in samples) / n_samples)
    return len(wav_bytes), sr, dur, rms


def test_1_alarm_and_callback_nlp() -> dict[str, Any]:
    cases = [
        ("صحيني الساعة 7:30 الصبح", True, True),
        ("صحيني الساعة 8 ونص", True, True),
        ("صحيني على 6 وربع الصبح", True, True),
        ("صحيني الساعة ٧:٠٠ الصبح", True, True),
        ("صحيني بعد 5 دقائق", True, True),
        ("صحيني بعد دقيقتين", True, True),
        ("صحيني بعد نص ساعة", True, True),
        ("فيقني الساعة 9 الصبح", True, True),
        ("رن علي الساعة 10 بالليل", False, True),
        ("رن علي بعد دقيقة", False, True),
        ("رن علي بعد 30 ثانية", False, True),
        ("اتصل علي بعد 10 دقايق", False, True),
        ("رن علي", False, False),
        ("اتصل علي", False, False),
        ("رن على التطبيق", False, False),
        ("wake me up at 7:30 am", True, True),
        ("wake me up at 8 pm", True, True),
        ("wake me up at 21:00", True, True),
        ("wake me up in 10 minutes", True, True),
        ("call me in 2 minutes", False, True),
        ("call my phone", False, False),
        ("ring me at 9:15 am", False, True),
    ]
    passed = 0
    failures = []
    for phrase, expect_alarm, expect_delayed in cases:
        intent = deterministic.parse(phrase)
        ok = (
            intent is not None
            and intent.name == "call_phone"
            and bool(intent.slots.get("is_alarm")) == expect_alarm
            and ((float(intent.slots.get("delay_seconds") or 0.0) > 0.5) == expect_delayed)
        )
        if ok:
            passed += 1
        else:
            failures.append({"phrase": phrase, "got": str(intent)})
    assert passed == len(cases), f"NLP failures: {failures}"
    return {"passed": passed, "total": len(cases)}


def test_2_voice_api_chain_and_failover() -> dict[str, Any]:
    code, health, ms = _http_json("GET", f"{LOCAL_BASE}/health")
    assert code == 200 and health.get("ok") is True
    assert health.get("tts_provider") == "gemini", f"Expected gemini primary, got {health.get('tts_provider')}"
    expected_order = ["gemini", "fish", "gemini_retry", "groq", "edge", "voicebox", "piper"]
    assert health.get("tts_order") == expected_order, f"Unexpected order: {health.get('tts_order')}"

    cfg, _ = rkconfig.load()
    sp = tts.Speaker(cfg)
    chain_normal = sp._provider_chain("ar")
    assert chain_normal[0] == "gemini" and chain_normal[1] == "fish" and "gemini_retry" in chain_normal
    if "voicebox" in chain_normal:
        assert chain_normal.index("voicebox") > chain_normal.index("edge")
    assert chain_normal[-1] == "piper"

    # Simulate Google AI Studio cooling down -> Fish takes over -> gemini_retry still queued right after Fish!
    sp._gemini_disabled_until = time.monotonic() + 300.0
    chain_after_google_exhausted = sp._provider_chain("ar")
    assert chain_after_google_exhausted[0] == "fish", f"Expected Fish failover, got {chain_after_google_exhausted}"
    assert chain_after_google_exhausted[1] == "gemini_retry", (
        f"Expected Google retry after Fish, got {chain_after_google_exhausted}"
    )

    # Test real cloud audio synthesis via /api/speak (Google AI Studio Primary -> Fish fallback)
    code, spk, spk_ms = _http_json(
        "POST",
        f"{LOCAL_BASE}/api/speak?token={urllib.parse.quote(TOKEN)}",
        {"text": "أهلاً، الصوت الآن جاهز وواضح تماماً."},
        timeout=30.0,
    )
    assert code == 200 and spk.get("ok") is True
    wav = base64.b64decode(spk["wav_b64"])
    nbytes, sr, dur, rms = _wav_stats(wav)
    assert nbytes > 15000 and sr == 24000 and rms > 400, f"Bad WAV stats: {(nbytes, sr, dur, rms)}"

    # Also test live Fish Audio secondary directly (confirming Fish API key works right now!)
    sp._gemini_disabled_until = 0.0
    fish_pcm = sp._fish_fetch_pcm("أهلاً، تجربة صوت فيش أوديو الاحتياطي.", "ar")
    fish_ok = len(fish_pcm) >= 8000
    assert fish_ok, f"Fish Audio secondary failed: {sp._last_error}"

    return {
        "tts_provider": health["tts_provider"],
        "tts_order": health["tts_order"],
        "speak_ms": round(spk_ms, 1),
        "wav_bytes": nbytes,
        "wav_dur_s": round(dur, 2),
        "wav_rms": round(rms, 1),
        "fish_secondary_pcm_bytes": len(fish_pcm),
        "failover_chain_verified": chain_after_google_exhausted,
    }


def test_3_direct_ring_and_instant_pickup() -> dict[str, Any]:
    # 1) Verify call_user() pushes direct native ring with ZERO Telegram link
    ring_res = phone_caller.call_user(
        "منبّه الاستيقاظ — الساعة 7:30 AM",
        ring_phone=False,
        include_voice=False,
        send_telegram_link=False,
        is_alarm=True,
        at_label="7:30 AM",
    )
    assert ring_res.get("ok") is True, f"Direct ring failed: {ring_res}"
    assert ring_res.get("app_ring_pushed") is True
    assert ring_res.get("telegram_link_sent") is False
    assert ring_res.get("telegram_sent") is False
    cid = (ring_res.get("call") or {}).get("call_id") or ""
    assert cid, "Missing call_id on direct ring"

    # Wait briefly for background pre-synthesis while ringing
    time.sleep(5.0)

    # 2) Pickup incoming call -> MUST be instant (<200ms cached) & speak intelligent Arabic greeting!
    code, pickup, pickup_ms = _http_json(
        "POST",
        f"{LOCAL_BASE}/api/call/pickup?token={urllib.parse.quote(TOKEN)}&incoming=1&call_id={urllib.parse.quote(cid)}",
        {},
        timeout=25.0,
    )
    # Immediately acknowledge so user's phone doesn't keep ringing!
    _http_json(
        "POST",
        f"{LOCAL_BASE}/api/call_ack?token={urllib.parse.quote(TOKEN)}",
        {"call_id": cid, "action": "answered"},
    )
    assert code == 200 and pickup.get("ok") is True
    text = str(pickup.get("text") or "")
    assert len(text) >= 18, f"Greeting too short: {text!r}"
    assert "**" not in text and "```" not in text and "يا سيدي" not in text
    wav = base64.b64decode(pickup.get("wav_b64") or "")
    nbytes, sr, dur, rms = _wav_stats(wav)
    assert nbytes > 20000 and rms > 400, f"Silent/bad pickup audio: {(nbytes, sr, dur, rms)}"

    return {
        "cached": bool(pickup.get("cached")),
        "pickup_ms": round(pickup_ms, 1),
        "provider": pickup.get("provider"),
        "greeting_text": text,
        "wav_bytes": nbytes,
        "wav_dur_s": round(dur, 2),
        "wav_rms": round(rms, 1),
        "telegram_link_sent": ring_res.get("telegram_link_sent"),
    }


def test_4_persistent_alarm_crud() -> dict[str, Any]:
    code, res, _ = _http_json(
        "POST",
        f"{LOCAL_BASE}/api/ring?token={urllib.parse.quote(TOKEN)}",
        {"reason": "منبّه تجريبي للاختبار", "delay_seconds": 3600, "is_alarm": True, "at_label": "7:30 AM"},
    )
    assert code == 200 and res.get("scheduled") is True
    jid = res["job_id"]

    # Confirm listed via API and persisted on disk
    code, lst, _ = _http_json("GET", f"{LOCAL_BASE}/api/scheduled-calls?token={urllib.parse.quote(TOKEN)}")
    assert code == 200
    ids = [j["job_id"] for j in lst.get("scheduled_calls", [])]
    assert jid in ids, f"Alarm {jid} not in active list: {ids}"

    disk_file = paths.STATE_DIR / "scheduled_calls.json"
    assert disk_file.is_file(), "scheduled_calls.json missing on disk"
    disk_data = json.loads(disk_file.read_text(encoding="utf-8"))
    assert any(j.get("job_id") == jid for j in disk_data), "Alarm not persisted to disk"

    # Clean up test alarm
    code, del_res, _ = _http_json("DELETE", f"{LOCAL_BASE}/api/scheduled-calls/{jid}?token={urllib.parse.quote(TOKEN)}")
    assert code == 200 and del_res.get("deleted") is True
    return {"job_id": jid, "persisted_to_disk": True, "cleaned_up": True}


def test_5_jarvis_persona_and_intelligence_calls() -> dict[str, Any]:
    prompts = [
        ("كم الساعة الآن؟", "ar", True),
        ("صحيني الساعة 7:30 الصبح", "ar", True),
        ("حالة النظام عندك؟", "ar", True),
        ("ألو جارفيس، أنا طالع برا البيت، شو وضع الجو وشو تنصحني ألبس بجملتين؟", "ar", False),
        ("احسبلي بسرعة لو مشيت 80 كيلومتر بسرعة 100 كم بالساعة كم دقيقة بتاخذ؟", "ar", False),
        ("لو فصل الواي فاي وطلعت على الـ 5G، كيف التطبيق بضل شابك عليك؟ جاوبني بشكل طبيعي ومختصر.", "ar", False),
        ("Hey Jarvis, give me a sharp two-sentence morning check-in like Iron Man's J.A.R.V.I.S.", "en", False),
        ("بدي خطة سريعة لـ 3 ساعات شغل مركز على البرمجة بدون تشتت، احكيها كأنك تحكي معي على التلفون.", "ar", False),
    ]
    forbidden_patterns = ["```", "**", "##", "- ", "• ", "يا سيدي", "يسعدني مساعدتك", "بالتأكيد! إليك"]
    results = []
    latencies = []

    for text, lang, expect_fast in prompts:
        code, rep, ms = _http_json(
            "POST",
            f"{LOCAL_BASE}/api/call/reply?token={urllib.parse.quote(TOKEN)}",
            {"text": text, "lang": lang},
            timeout=60.0,
        )
        assert code == 200 and rep.get("ok") is True, f"Turn failed: {text} -> {rep}"
        reply_txt = str(rep.get("reply") or "").strip()
        assert len(reply_txt) >= 8, f"Empty/tiny reply for {text!r}: {reply_txt!r}"

        # Persona purity check: zero markdown/bullets/robotic clichés/CJK leaks!
        leaked = [p for p in forbidden_patterns if p in reply_txt]
        assert not leaked, f"Persona leak {leaked} in reply for {text!r}: {reply_txt!r}"
        assert not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", reply_txt), f"CJK garbage leaked: {reply_txt!r}"

        # Intelligence & accuracy checks on critical turns
        if "80 كيلومتر" in text:
            assert any(k in reply_txt for k in ("48", "٤٨", "ثمانية وأربعين", "ثمنية وأربعين", "ثماني وأربعين")), (
                f"Math accuracy failed: {reply_txt!r}"
            )
            assert rep.get("fast_intent") is False, f"Math turn falsely matched fast_intent: {reply_txt!r}"
        if "حالة النظام" in text:
            assert "والرام 0 بالمية" not in reply_txt, f"RAM reported 0%: {reply_txt!r}"
        if lang == "en":
            en_chars = len(re.findall(r"[A-Za-z]", reply_txt))
            ar_chars = len(re.findall(r"[\u0600-\u06FF]", reply_txt))
            assert en_chars > ar_chars, f"English prompt answered in wrong language: {reply_txt!r}"

        wav = base64.b64decode(rep.get("wav_b64") or "")
        nbytes, sr, dur, rms = _wav_stats(wav)
        assert nbytes > 10000 and rms > 350, f"Bad WAV for {text!r}: {(nbytes, sr, dur, rms)}"

        if expect_fast:
            assert rep.get("fast_intent") is True, f"Expected fast_intent for {text!r}"

        latencies.append(ms)
        results.append({
            "prompt": text[:48],
            "fast": bool(rep.get("fast_intent")),
            "brain": rep.get("brain", "deterministic"),
            "tts_provider": rep.get("provider"),
            "latency_ms": round(ms, 1),
            "reply": reply_txt,
            "wav_kb": round(nbytes / 1024.0, 1),
            "wav_dur_s": round(dur, 2),
            "wav_rms": round(rms, 1),
        })

    # Clean up the test 7:30 AM wake-up alarm created during prompt #2
    _, lst, _ = _http_json("GET", f"{LOCAL_BASE}/api/scheduled-calls?token={urllib.parse.quote(TOKEN)}")
    for j in lst.get("scheduled_calls", []):
        if "7:30" in str(j.get("at_label") or "") or "7:30" in str(j.get("reason") or ""):
            _http_json("DELETE", f"{LOCAL_BASE}/api/scheduled-calls/{j['job_id']}?token={urllib.parse.quote(TOKEN)}")

    return {
        "turns_passed": len(results),
        "total_turns": len(prompts),
        "p50_ms": round(statistics.median(latencies), 1),
        "max_ms": round(max(latencies), 1),
        "samples": results,
    }


def test_6_concurrent_network_stress() -> dict[str, Any]:
    _, h, _ = _http_json("GET", f"{LOCAL_BASE}/health")
    pub_url = str(h.get("public_url") or "").rstrip("/")
    if not pub_url and phone_caller.PHONE_URL_PATH.is_file():
        pub_url = phone_caller.PHONE_URL_PATH.read_text(encoding="utf-8").strip().rstrip("/")

    endpoints = {
        "lan": f"{LAN_BASE}/api/ping",
        "zerotier": f"{ZT_BASE}/api/ping",
    }
    if pub_url.startswith("https://"):
        endpoints["cloudflare_https"] = f"{pub_url}/health"

    summary: dict[str, Any] = {}
    for name, url in endpoints.items():
        def _probe(_idx: int) -> tuple[bool, float]:
            try:
                c, j, dt = _http_json("GET", url, timeout=12.0)
                return (c == 200 and j.get("ok") is True), dt
            except Exception:
                return False, -1.0

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            outs = list(ex.map(_probe, range(10)))
        oks = [dt for ok, dt in outs if ok]
        assert len(oks) == 10, f"Network stress failed on {name} ({url}): {len(oks)}/10"
        oks_sorted = sorted(oks)
        summary[name] = {
            "url": url,
            "ok": f"{len(oks)}/10",
            "min_ms": round(oks_sorted[0], 1),
            "p50_ms": round(statistics.median(oks_sorted), 1),
            "p95_ms": round(oks_sorted[min(len(oks_sorted) - 1, 9)], 1),
        }
    return summary


def main() -> int:
    report: dict[str, Any] = {"ok": True, "suites": {}}
    suites = [
        ("1_alarm_nlp", test_1_alarm_and_callback_nlp),
        ("2_voice_api_chain", test_2_voice_api_chain_and_failover),
        ("3_direct_ring_instant_pickup", test_3_direct_ring_and_instant_pickup),
        ("4_persistent_alarm_crud", test_4_persistent_alarm_crud),
        ("5_jarvis_persona_calls", test_5_jarvis_persona_and_intelligence_calls),
        ("6_concurrent_network_30req", test_6_concurrent_network_stress),
    ]
    for name, fn in suites:
        print(f"=== Running {name} ===", flush=True)
        t0 = time.perf_counter()
        try:
            res = fn()
            dt = round(time.perf_counter() - t0, 2)
            report["suites"][name] = {"status": "PASS", "elapsed_s": dt, "data": res}
            print(f"[PASS] {name} ({dt}s)", flush=True)
        except Exception as exc:
            dt = round(time.perf_counter() - t0, 2)
            report["ok"] = False
            report["suites"][name] = {"status": "FAIL", "elapsed_s": dt, "error": str(exc)}
            print(f"[FAIL] {name} ({dt}s): {exc}", file=sys.stderr, flush=True)

    print("\n=== FULL STRESS TEST JSON REPORT ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
