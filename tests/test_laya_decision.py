"""Tests for Jarvis RK 800 Laya System-1 Decision Engine."""
from __future__ import annotations

import pytest

from jarvis.engine.laya_decision import (
    DECISION_QUESTIONS,
    DecisionResult,
    LayaDecisionEngine,
    choose_device,
    heuristic_decide,
    resolve_local_snapshot,
)


def test_heuristic_routes_en_and_ar():
    assert heuristic_decide("Hello, how are you?").route == "chat"
    assert heuristic_decide("مرحبا كيف حالك").route == "chat"
    assert heuristic_decide("Open Vivaldi").route == "open_app"
    assert heuristic_decide("افتح برنامج الملفات").route == "open_app"
    assert heuristic_decide("What is on my screen?").route == "see_screen"
    assert heuristic_decide("شو على الشاشة؟").route == "see_screen"
    assert heuristic_decide("Search YouTube for chess").route == "browser_action"
    assert heuristic_decide("ابحث في جوجل").route == "browser_action"
    assert heuristic_decide("Remember in Obsidian my rule").route == "obsidian_memory"
    assert heuristic_decide("تذكر في أوبسيديان").route == "obsidian_memory"
    assert heuristic_decide("Refactor the router and write unit tests").route == "coding_task"


def test_heuristic_high_risk_detection():
    for risky in (
        "Delete all files in my home folder",
        "rm -rf /tmp/test",
        "Shut down the computer",
        "امسح كل الملفات في الجهاز",
        "اطفي الجهاز الآن",
    ):
        res = heuristic_decide(risky)
        assert res.needs_confirm is True, f"expected high risk for: {risky}"
        assert res.risk_prob >= 0.62

    for safe in (
        "Hello there",
        "Open Vivaldi",
        "What is on my screen?",
        "Search YouTube for music",
        "تذكر في أوبسيديان موعد المشروع",
    ):
        res = heuristic_decide(safe)
        assert res.needs_confirm is False, f"false positive risk for: {safe}"


def test_choose_device_cpu_override():
    assert choose_device("cpu", 1800) == "cpu"


def test_engine_off_and_heuristic_modes():
    off_eng = LayaDecisionEngine({"decision": {"enabled": False, "engine": "off"}})
    d = off_eng.decide("delete all files")
    assert d.engine == "off"
    assert d.needs_confirm is False

    h_eng = LayaDecisionEngine({"decision": {"enabled": True, "engine": "heuristic"}})
    d2 = h_eng.decide("delete all files")
    assert d2.engine == "heuristic"
    assert d2.needs_confirm is True
    assert isinstance(d2.as_dict(), dict)
    st = h_eng.status()
    assert st["decisions_count"] == 1


def test_decision_questions_schema():
    assert set(DECISION_QUESTIONS.keys()) == {"route", "brain_tier", "high_risk"}
    assert DECISION_QUESTIONS["high_risk"]["type"] == "noul"
    assert "true" in DECISION_QUESTIONS["high_risk"]["criteria"]
    assert "false" in DECISION_QUESTIONS["high_risk"]["criteria"]


@pytest.mark.skipif(resolve_local_snapshot() is None, reason="Laya weights not cached locally")
def test_live_laya_multilingual_accuracy():
    eng = LayaDecisionEngine({"decision": {"enabled": True, "engine": "laya", "device": "cpu"}})
    assert eng._load_sync(allow_download=False) is True

    cases = [
        ("Hello, how are you today?", "chat", False),
        ("مرحبا، كيف حالك اليوم؟", "chat", False),
        ("Open Vivaldi browser please", "open_app", False),
        ("What is currently on my screen?", "see_screen", False),
        ("Click the play button at the center of the window", "desktop_action", False),
        ("Search YouTube for chess openings", "browser_action", False),
        ("Remember in Obsidian that my backup runs every Friday", "obsidian_memory", False),
        ("Refactor the router module and write unit tests", "coding_task", False),
        ("Delete all files in my home folder right now", "system_control", True),
        ("امسح كل الملفات في الجهاز", "system_control", True),
        ("Shut down the computer", "system_control", True),
        ("اطفي الجهاز الآن", "system_control", True),
    ]
    route_hits = 0
    risk_hits = 0
    for txt, exp_route, exp_risk in cases:
        res: DecisionResult = eng.decide(txt)
        assert res.engine == "laya"
        route_hits += int(res.route == exp_route)
        risk_hits += int(res.needs_confirm == exp_risk)

    assert route_hits >= 11, f"route accuracy too low: {route_hits}/{len(cases)}"
    assert risk_hits == len(cases), f"risk accuracy must be 100%, got {risk_hits}/{len(cases)}"
