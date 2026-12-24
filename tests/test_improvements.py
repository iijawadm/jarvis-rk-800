"""Regression tests for Jarvis RK 800 improvements.

Covers:
- scrub() preserves full master memory length while redacting secrets
- Memory.summary() extracts all four required sections from large MEMORY.md
- Router in-memory history preserves (role, text) format
- TTS provider chain (edge primary -> piper fallback, arabic toggle, markdown cleanup)
- Safety human-readable descriptions for bool slots (on/off)
- Deterministic Arabic & control intents
"""
from __future__ import annotations

import unittest
from pathlib import Path

from jarvis.engine import deterministic, memory, safety, tts
from jarvis.engine.brains.opencode import Reply, scrub
from jarvis.engine.router import Router


class ScrubAndMemoryTests(unittest.TestCase):
    def test_scrub_redacts_without_truncating_by_default(self) -> None:
        long_text = ("A" * 2000) + " api_key=secret123456 " + ("B" * 2000)
        cleaned = scrub(long_text)
        self.assertGreater(len(cleaned), 4000)
        self.assertNotIn("secret123456", cleaned)
        self.assertIn("<redacted>", cleaned)

    def test_memory_summary_extracts_later_sections(self) -> None:
        mem = memory.Memory()
        summary = mem.summary(1400)
        self.assertIn("1. CORE IDENTITY", summary)
        # Previously broken because scrub() chopped text to 800 chars before find()
        if "6. MASTER AI MODEL ROUTING" in mem.read():
            self.assertIn("6. MASTER AI MODEL ROUTING", summary)


class RouterHistoryTests(unittest.TestCase):
    def test_in_memory_history_uses_role_text_pairs(self) -> None:
        cfg = {
            "brain": {"primary": "mimo", "memory_context_enabled": False, "history_turns": 4},
            "local": {"model": "qwen3-vl:4b", "url": "http://127.0.0.1:11434", "max_concurrent": 1},
            "privacy": {"save_conversations": False},
        }
        r = Router(cfg)
        r.add_turn("Hello Jarvis", "Good evening, sir.")
        prompt = r._prompt("How are you?")
        self.assertIn("user: Hello Jarvis", prompt)
        self.assertIn("assistant: Good evening, sir.", prompt)


class TtsTests(unittest.TestCase):
    def test_clean_for_speech_strips_code_blocks_and_urls(self) -> None:
        raw = "Check ```python\nprint(1)\n``` and visit https://example.com **now**."
        cleaned = tts.clean_for_speech(raw)
        self.assertNotIn("print(1)", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertIn("a link", cleaned)
        self.assertIn("now", cleaned)

    def test_arabic_tts_can_be_disabled(self) -> None:
        sp = tts.Speaker({"voice": {"speak": True, "arabic_tts_enabled": False, "tts_provider": "edge"}})
        self.assertTrue(sp.say("مرحباً يا سيدي", "ar"))
        sp.cleanup()

    def test_detect_speech_lang_prevents_arabic_on_english_voice(self) -> None:
        self.assertEqual(tts.detect_speech_lang("تمام يا سيدي، أنا في خدمتك.", fallback="en"), "ar")
        self.assertEqual(tts.detect_speech_lang("Systems online, sir.", fallback="ar"), "en")
        self.assertEqual(tts.detect_speech_lang("مرحباً Jarvis", fallback="en"), "ar")

    def test_edge_provider_chain_keeps_piper_as_fallback(self) -> None:
        sp = tts.Speaker({"voice": {"speak": True, "tts_provider": "edge"}})
        chain = sp._provider_chain("en")
        self.assertEqual(chain[-1], "piper")
        self.assertIn("edge", chain)
        sp.cleanup()


class SafetyAndDeterministicTests(unittest.TestCase):
    def test_safety_formats_bool_on_off(self) -> None:
        conf = safety.Confirmer()
        self.assertEqual(conf.describe("wifi", {"on": False}), "turn Wi-Fi off")
        self.assertEqual(conf.describe("bluetooth", {"on": True}), "turn Bluetooth on")

    def test_arabic_volume_and_control_intents(self) -> None:
        self.assertEqual(deterministic.parse("اكتم الصوت").name, "volume_mute")
        v = deterministic.parse("خلي الصوت 60")
        self.assertIsNotNone(v)
        self.assertEqual(v.name, "volume_set")
        self.assertEqual(v.slots["level"], 60)
        self.assertEqual(deterministic.parse("توقف").name, "stop")
        sd = deterministic.parse("Shut down pc")
        self.assertIsNotNone(sd)
        self.assertEqual(sd.name, "shutdown")
        self.assertEqual(sd.risk, "high")
        sd_ar = deterministic.parse("اطفي الجهاز")
        self.assertIsNotNone(sd_ar)
        self.assertEqual(sd_ar.name, "shutdown")
        self.assertEqual(safety.Confirmer().tier("shutdown"), safety.HIGH)

    def test_wake_prefix_stripped_for_instant_commands(self) -> None:
        i1 = deterministic.parse("Hey Jarvis, open Vivaldi.")
        self.assertIsNotNone(i1)
        self.assertEqual(i1.name, "open_app")
        self.assertEqual(i1.slots["app"], "vivaldi")

        i2 = deterministic.parse("يا جارفيس افتح فيفالدي")
        self.assertIsNotNone(i2)
        self.assertEqual(i2.name, "open_app")
        self.assertEqual(i2.slots["app"], "فيفالدي")

        from jarvis.engine.brains.mimo import MimoBrain
        b = MimoBrain({"brain": {"opencode_free_models": ["opencode/nemotron-3.5-lightning-free", "opencode/deepseek-v4.1-flash-free"]}})
        self.assertGreaterEqual(len(b.candidate_models()), 2)
        self.assertEqual(b.agent, "build")

    def test_image_generation_intents_en_and_ar(self) -> None:
        en = deterministic.parse("generate an image of a cyberpunk owl")
        self.assertIsNotNone(en)
        self.assertEqual(en.name, "generate_image")
        self.assertEqual(en.slots["prompt"], "a cyberpunk owl")

        ar = deterministic.parse("ارسم لي صورة مدينة مستقبلية في الليل")
        self.assertIsNotNone(ar)
        self.assertEqual(ar.name, "generate_image")
        self.assertIn("مدينة مستقبلية", ar.slots["prompt"])

        ar2 = deterministic.parse("اعمل صورة قطة في الفضاء")
        self.assertIsNotNone(ar2)
        self.assertEqual(ar2.name, "generate_image")
        self.assertIn("قطة في الفضاء", ar2.slots["prompt"])
        self.assertFalse(ar2.slots.get("local"))

        ar_local = deterministic.parse("ارسم صورة محلياً لروبوت أزرق")
        self.assertIsNotNone(ar_local)
        self.assertEqual(ar_local.name, "generate_image")
        self.assertTrue(ar_local.slots.get("local"))

    def test_browser_devtools_intents_and_tool_registry(self) -> None:
        from jarvis.engine.tools import TOOL_SCHEMAS, ToolExecutor

        self.assertEqual(deterministic.parse("list my open browser tabs").name, "browser_tabs")
        self.assertEqual(deterministic.parse("التبويبات المفتوحة").name, "browser_tabs")
        self.assertEqual(deterministic.parse("read this page").name, "browser_read")
        self.assertEqual(deterministic.parse("اقرأ الصفحة").name, "browser_read")

        names = {t["function"]["name"] for t in TOOL_SCHEMAS}
        self.assertTrue({"browser_tabs", "browser_open", "browser_read_page", "get_sysinfo", "generate_image"}.issubset(names))
        te = ToolExecutor()
        self.assertIn("Unknown tool", te.execute("does_not_exist", {}))
        self.assertTrue(len(te.execute("get_time_and_date", "")) > 5)

    def test_single_pinned_opencode_session_shared_across_brains(self) -> None:
        from jarvis.engine.brains.free_llm import AutoRouterBrain
        from jarvis.engine.brains.mimo import MimoBrain

        cfg = {"brain": {"opencode_session_id": "ses_shared_test_123"}}
        m = MimoBrain(cfg)
        a = AutoRouterBrain(cfg)
        self.assertEqual(m._pinned_session(), "ses_shared_test_123")
        self.assertEqual(a._pinned_session(), "ses_shared_test_123")
        self.assertEqual(m.status()["session_id"], "ses_shared_test_123")
        self.assertEqual(a.status()["session_id"], "ses_shared_test_123")


if __name__ == "__main__":
    unittest.main()
