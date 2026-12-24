"""Tests for accelerated Tine & DeskDive transports and cached envelope reuse."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

from jarvis.engine.deskdive_bridge import DeskDiveLiveClient, _compress_for_vision, _tine_key_norm


def test_tine_key_norm():
    assert _tine_key_norm("Control_L") == "ctrl"
    assert _tine_key_norm("Enter") == "Return"
    assert _tine_key_norm("Esc") == "Escape"
    assert _tine_key_norm("Page_Down") == "page_down"


def test_tine_action_to_inputd_mapping():
    c = DeskDiveLiveClient(engine="tine")
    c._screen_size = (1920, 1080)

    clk = c._tine_action_to_inputd({
        "click": {"target": {"point": {"x": 0.5, "y": 0.5}}, "button": "left", "count": 2}
    })
    assert clk == {"action": "click", "x": 960, "y": 540, "button": "left", "double": True}

    txt = c._tine_action_to_inputd({"text": "hello"})
    assert txt == {"action": "type", "text": "hello", "delay_ms": 2}

    key = c._tine_action_to_inputd({"key": {"chord": ["Control_L", "l"]}})
    assert key == {"action": "key", "combo": "ctrl+l"}


def test_deskdive_act_reuses_cached_envelope():
    """Ensure _act_deskdive skips redundant desktop_observe when envelope is cached."""
    c = DeskDiveLiveClient(engine="deskdive")
    c._last_envelope = {"seq": 5, "session_id": "s1", "command_id": "init"}
    c._proc = MagicMock()
    c._proc.poll.return_value = None

    calls: list[str] = []

    def fake_rpc(method, params=None):
        name = (params or {}).get("name", "")
        calls.append(name)
        return {"result": {"ok": True}}

    c._rpc_locked = fake_rpc  # type: ignore[method-assign]
    c._ensure_locked = lambda: c._proc  # type: ignore[method-assign]

    res = c._act_deskdive({"move": {"target": {"point": {"x": 0.5, "y": 0.5}}}})
    assert res == {"ok": True}
    assert calls == ["desktop_act"], f"expected NO redundant observe, got: {calls}"
    assert c._last_envelope["seq"] == 6


def test_deskdive_act_falls_back_on_error_and_reobserves():
    c = DeskDiveLiveClient(engine="deskdive")
    c._last_envelope = {"seq": 10, "session_id": "s1", "command_id": "old"}
    c._proc = MagicMock()
    c._proc.poll.return_value = None

    calls: list[str] = []

    def fake_rpc(method, params=None):
        name = (params or {}).get("name", "")
        calls.append(name)
        if len(calls) == 1:
            return {"error": {"message": "seq mismatch"}}
        if name == "desktop_observe":
            return {"result": {"content": [{"type": "text", "text": json.dumps({"envelope": {"seq": 20, "session_id": "s1"}})}]}}
        return {"result": {"ok": True}}

    c._rpc_locked = fake_rpc  # type: ignore[method-assign]
    c._ensure_locked = lambda: c._proc  # type: ignore[method-assign]

    res = c._act_deskdive({"move": {"target": {"point": {"x": 0.2, "y": 0.3}}}})
    assert res == {"ok": True}
    assert calls == ["desktop_act", "desktop_observe", "desktop_act"]
    assert c._last_envelope["seq"] == 21


def test_compress_for_vision_returns_jpeg():
    import io
    from PIL import Image

    im = Image.new("RGB", (1920, 1080), (16, 32, 64))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    mime, b64, w, h = _compress_for_vision(buf.getvalue())
    assert mime == "image/jpeg"
    assert len(b64) > 100
    assert w <= 960 and h <= 540
