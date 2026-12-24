---
name: telegram-media
description: Send photos, videos, screenshots, voice notes, audio clips, and files directly to the user's own configured Telegram chat (`allowed_chat_ids`).
---

# Telegram Media Sender

Configure `~/.config/opencode/telegram-bridge/config.json` with your `bot_token` and `allowed_chat_ids` (never commit this file).

## Tools
- `desktop_send_telegram_photo(path, caption="", as_document=false)`
- `desktop_send_telegram_video(path, caption="", as_document=false, auto_compress=true)`
- `desktop_send_telegram_media(paths=[...], caption="", kind="auto", as_document=false)`
- `desktop_send_telegram_screen(caption="Live desktop screen")`

## Security Boundaries
- Backend module: `jarvis/engine/actions/telegram_media.py`
- Target `chat_id` is strictly validated against `allowed_chat_ids`.
- Never echo or log `bot_token`.
