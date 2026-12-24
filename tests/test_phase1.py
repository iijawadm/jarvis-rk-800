"""Phase 1 tests: routing order, context injection and cooldown recovery."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from jarvis.engine.brains.free_llm import AutoRouterBrain
from jarvis.engine.brains.opencode import Reply
from jarvis.engine.conversation import ConversationStore
from jarvis.engine.router import PROVIDER_ORDER, Router


def base_cfg() -> dict:
    return {
        "brain": {
            "primary": "mimo",
            "online_enabled": True,
            "auto_router_enabled": True,
            "fallback_enabled": True,
            "memory_context_enabled": True,
            "history_turns": 4,
            "mimo_timeout": 5.0,
            "mimo_cooldown": 30.0,
            "auto_router_timeout": 5.0,
            "auto_router_cooldown": 30.0,
        },
        "local": {
            "model": "qwen3-vl:4b",
            "url": "http://127.0.0.1:11434",
            "max_concurrent": 1,
        },
        "privacy": {"save_conversations": False},
    }


class FakeBrain:
    def __init__(self, name: str, *, ok: bool = False, text: str = "",
                 error: str = "failure"):
        self.name = name
        self.model = name
        self.url = "http://local.invalid"
        self.ok = ok
        self.text = text
        self.error = error
        self.prompt: str | None = None
        self.calls = 0

    def enabled(self) -> bool:
        return True

    def tripped(self) -> bool:
        return False

    def status(self) -> dict:
        return {"enabled": self.enabled(), "tripped": False,
                "model": self.name, "failures": 0, "error": self.error}

    def ask(self, prompt: str, **_kwargs) -> Reply:
        self.calls += 1
        self.prompt = prompt
        return Reply(
            text=self.text or self.name.upper(),
            ok=self.ok,
            source=self.name,
            error=None if self.ok else self.error,
        )


class FakeMemory:
    def __init__(self, text: str):
        self.text = text

    def summary(self, _max_chars: int = 1800) -> str:
        return self.text


class FakeConversation:
    def __init__(self, turns=None):
        self.turns = list(turns or [])
        self.saved: list[tuple[str, str]] = []

    def recent(self, _limit: int = 16):
        return list(self.turns)

    def count(self) -> int:
        return len(self.turns) + len(self.saved)

    def add_turn(self, user: str, assistant: str, **_kwargs) -> None:
        self.saved.append((user, assistant))

    def clear(self) -> None:
        self.turns.clear()
        self.saved.clear()


class Phase1RoutingTests(unittest.TestCase):
    def test_provider_priority_is_fixed(self) -> None:
        self.assertEqual(PROVIDER_ORDER, ("mimo", "free_llm", "local"))

    def test_fallback_order_and_source_reporting(self) -> None:
        router = Router(base_cfg())
        router.mimo = FakeBrain("mimo", error="quota reached")
        router.auto_router = FakeBrain("free_llm", error="timeout")
        router.local = FakeBrain("local", ok=True, text="Local answer")

        reply = router.answer("hello")

        self.assertTrue(reply.ok)
        self.assertEqual(reply.source, "local")
        self.assertEqual(reply.text, "Local answer")
        self.assertEqual(
            [router.mimo.calls, router.auto_router.calls, router.local.calls],
            [1, 1, 1],
        )
        status = router.status()
        self.assertEqual(status["order"], ["mimo", "free_llm", "local"])
        self.assertIn("free_llm", status)

    def test_no_fallback_when_disabled(self) -> None:
        cfg = base_cfg()
        cfg["brain"]["fallback_enabled"] = False
        router = Router(cfg)
        router.mimo = FakeBrain("mimo", error="quota")
        router.auto_router = FakeBrain("free_llm", ok=True, text="Should not run")
        router.local = FakeBrain("local", ok=True, text="Should not run")

        reply = router.answer("hello")

        self.assertFalse(reply.ok)
        self.assertEqual(router.auto_router.calls, 0)
        self.assertEqual(router.local.calls, 0)

    def test_memory_and_history_are_injected(self) -> None:
        conversation = FakeConversation([
            ("user", "remember the blue folder"),
            ("assistant", "I will remember the blue folder."),
        ])
        router = Router(
            base_cfg(),
            memory=FakeMemory("Identity: Jarvis RK 800. Always be honest."),
            conversation=conversation,
        )
        router.mimo = FakeBrain("mimo", ok=True, text="Done")

        router.answer("what did I ask you to remember?")

        prompt = router.mimo.prompt or ""
        self.assertIn("Identity: Jarvis RK 800. Always be honest.", prompt)
        self.assertIn("remember the blue folder", prompt)
        self.assertIn("Current message: what did I ask you to remember?", prompt)
        self.assertEqual(conversation.saved[0][0], "what did I ask you to remember?")

    def test_memory_can_be_disabled(self) -> None:
        cfg = base_cfg()
        cfg["brain"]["memory_context_enabled"] = False
        router = Router(cfg, memory=FakeMemory("SECRET MEMORY MARKER"))
        router.mimo = FakeBrain("mimo", ok=True, text="Done")

        router.answer("hello")

        self.assertNotIn("SECRET MEMORY MARKER", router.mimo.prompt or "")


class Phase1BrainStateTests(unittest.TestCase):
    def test_auto_router_cooldown_and_recovery(self) -> None:
        brain = AutoRouterBrain(base_cfg())
        brain.exe = lambda: "/usr/bin/opencode"  # type: ignore[method-assign]
        self.assertTrue(brain.enabled())
        self.assertEqual(brain.model, "free-llm/auto:fast")

        brain._record_failure("quota reached", retry_after=3600)
        self.assertFalse(brain.tripped())
        brain._record_failure("quota reached", retry_after=3600)
        self.assertTrue(brain.tripped())
        self.assertGreater(brain.status()["quota_retry_in"], 0)

        brain._disabled_until = time.monotonic() - 1.0
        self.assertFalse(brain.tripped())
        self.assertEqual(brain._consecutive_failures, 0)

    def test_auto_router_can_be_disabled(self) -> None:
        cfg = base_cfg()
        cfg["brain"]["auto_router_enabled"] = False
        brain = AutoRouterBrain(cfg)
        brain.exe = lambda: "/usr/bin/opencode"  # type: ignore[method-assign]
        self.assertFalse(brain.enabled())


class Phase1ConversationStoreTests(unittest.TestCase):
    def test_conversation_survives_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "conversations.sqlite3"
            first = ConversationStore(True, db)
            first.add_turn("hello", "Jarvis online", source="local", lang="en")
            self.assertEqual(first.count(), 2)
            first.close()

            second = ConversationStore(True, db)
            rows = second.recent(10)
            self.assertEqual(rows, [("user", "hello"), ("assistant", "Jarvis online")])
            second.close()

    def test_disabled_store_keeps_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = ConversationStore(False, Path(folder) / "off.sqlite3")
            store.add_turn("hello", "ignored")
            self.assertEqual(store.recent(10), [])
            self.assertEqual(store.count(), 0)


if __name__ == "__main__":
    unittest.main()
