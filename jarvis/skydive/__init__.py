"""Jarvis Skydive — ultra-fast native GNOME Wayland visual & voice desktop companion.

Combines:
- Laya (System-1 route + risk gate, EN/AR)
- computer-use-linux (Rust AT-SPI semantic tree + batching)
- Tine (WinRects exact GNOME Wayland window focus, live screenshot, glowing cursor,
  smooth drag & multi-point draw_path via /dev/uinput)
- Vision brain: Cloud gemini-3.1-flash-lite (0 MiB VRAM, ~700 ms) OR local Ollama qwen3-vl:2b
- Voice: Groq Whisper Large-v3-Turbo (~800 ms AR+EN) + Google Gemini TTS (Enceladus)
"""
