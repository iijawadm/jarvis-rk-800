"""Reliable Telegram media sender for Jarvis RK 800 (photos, videos, audio, documents).

Uses the user's own configured Telegram bridge credentials from
~/.config/opencode/telegram-bridge/config.json (strictly restricted to the user's
allowed_chat_ids) and uploads over IPv4 HTTP/1.1 with automatic retries, ffprobe
metadata extraction, cover-thumbnail generation, and optional auto-compression
for files exceeding Telegram Bot API limits (10 MB photos / 50 MB videos & files).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
BRIDGE_CFG = Path.home() / ".config/opencode/telegram-bridge/config.json"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg", ".3gp"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac"}

MAX_PHOTO_BYTES = 9_500_000      # Telegram sendPhoto limit is 10 MB
MAX_BOT_FILE_BYTES = 49_000_000  # Telegram Bot API upload limit is 50 MB

SEARCH_ROOTS = [
    Path.home() / "Pictures",
    Path.home() / "Videos",
    Path.home() / "Downloads",
    Path.home() / "Desktop",
    Path.home() / "Documents" / "projcts",
    Path.home() / "Documents",
]


def _load_credentials(chat_id: int | str | None = None) -> tuple[str, str]:
    if not BRIDGE_CFG.is_file():
        raise RuntimeError(f"Telegram bridge config not found at {BRIDGE_CFG}")
    cfg = json.loads(BRIDGE_CFG.read_text(encoding="utf-8"))
    token = str(cfg.get("bot_token") or "").strip()
    allowed = [str(x) for x in (cfg.get("allowed_chat_ids") or cfg.get("allowed_user_ids") or [])]
    if not token or not allowed:
        raise RuntimeError("Telegram bot_token or allowed_chat_ids missing in bridge config.")
    target = str(chat_id).strip() if chat_id is not None else allowed[0]
    if target not in allowed:
        raise PermissionError(f"Chat ID {target} is not in allowed_chat_ids.")
    return token, target


def resolve_media_path(raw: str | Path) -> tuple[Path, bool]:
    """Resolve a local path (with ~ expansion or filename search) or download an http(s) URL.

    Returns (path, is_temp).
    """
    s = str(raw).strip()
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(s)
        ext = Path(parsed.path).suffix.lower()
        if not ext or len(ext) > 6:
            ext = ".bin"
        fd, tmp = tempfile.mkstemp(prefix="jarvis_tg_dl_", suffix=ext)
        os.close(fd)
        req = urllib.request.Request(s, headers={"User-Agent": "JarvisRK800/1.0"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            data = resp.read()
        p = Path(tmp)
        if ext == ".bin":
            if "jpeg" in ctype or "jpg" in ctype:
                p = p.with_suffix(".jpg")
            elif "png" in ctype:
                p = p.with_suffix(".png")
            elif "webp" in ctype:
                p = p.with_suffix(".webp")
            elif "mp4" in ctype:
                p = p.with_suffix(".mp4")
            Path(tmp).unlink(missing_ok=True)
        p.write_bytes(data)
        return p, True

    p = Path(os.path.expanduser(s))
    if p.is_file():
        return p.resolve(), False

    # Fuzzy basename match in common user media folders if a bare filename was given
    needle = p.name.lower()
    if needle and "/" not in s:
        candidates: list[Path] = []
        for root in SEARCH_ROOTS:
            if not root.is_dir():
                continue
            for hit in root.rglob("*"):
                if hit.is_file() and needle in hit.name.lower():
                    candidates.append(hit)
                    if len(candidates) >= 25:
                        break
        if candidates:
            candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            return candidates[0].resolve(), False

    raise FileNotFoundError(f"Media file not found: {raw}")


def detect_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return "document"


def _curl_telegram(token: str, method: str, fields: list[tuple[str, str]], timeout: int = 240) -> dict[str, Any]:
    cmd = [
        "curl", "-4", "--http1.1", "-sS",
        "--retry", "3", "--retry-all-errors", "--retry-delay", "2",
        "--max-time", str(timeout),
    ]
    for k, v in fields:
        cmd += ["-F", f"{k}={v}"]
    cmd.append(f"https://api.telegram.org/bot{token}/{method}")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"curl {method} failed (rc={proc.returncode}): {proc.stderr.strip()[:260]}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"Invalid Telegram JSON from {method}: {proc.stdout[:200]}") from exc
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} error: {data.get('description') or data}")
    return data


def _probe_video(path: Path) -> tuple[int, int, int]:
    try:
        p = subprocess.run(
            [
                FFPROBE, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json",
                str(path),
            ],
            capture_output=True, text=True, check=True, timeout=20,
        )
        info = json.loads(p.stdout)
        st = (info.get("streams") or [{}])[0]
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        dur = int(round(float((info.get("format") or {}).get("duration") or 0)))
        return w, h, dur
    except Exception:
        return 0, 0, 0


def _make_video_thumbnail(video_path: Path, dur: int) -> Path | None:
    fd, tmp = tempfile.mkstemp(prefix="jarvis_tg_thumb_", suffix=".jpg")
    os.close(fd)
    thumb = Path(tmp)
    seek = min(max(dur * 0.12, 0.5), 4.0) if dur > 1 else 0.0
    try:
        subprocess.run(
            [
                FFMPEG, "-y", "-loglevel", "error",
                "-ss", f"{seek:.2f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'",
                "-q:v", "4",
                str(thumb),
            ],
            check=True, timeout=25,
        )
        if thumb.is_file() and 0 < thumb.stat().st_size <= 195_000:
            return thumb
    except Exception:
        pass
    thumb.unlink(missing_ok=True)
    return None


def _compress_photo_if_needed(path: Path) -> tuple[Path, bool]:
    if path.stat().st_size <= MAX_PHOTO_BYTES and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
        return path, False
    fd, tmp = tempfile.mkstemp(prefix="jarvis_tg_photo_", suffix=".jpg")
    os.close(fd)
    out = Path(tmp)
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-i", str(path),
            "-vf", "scale='min(2560,iw)':'min(2560,ih)':force_original_aspect_ratio=decrease",
            "-q:v", "3",
            str(out),
        ],
        check=True, timeout=30,
    )
    return out, True


def _compress_video_for_telegram(path: Path, dur: int) -> Path:
    fd, tmp = tempfile.mkstemp(prefix="jarvis_tg_vid_", suffix=".mp4")
    os.close(fd)
    out = Path(tmp)
    # Target ~42 MB total so it always fits safely under Telegram's 50 MB Bot API cap
    safe_dur = max(dur, 10)
    total_kbps = int((42 * 8 * 1024) / safe_dur)
    audio_kbps = 128
    video_kbps = max(450, min(4500, total_kbps - audio_kbps))
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-i", str(path),
            "-vf", "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.2)}k", "-bufsize", f"{video_kbps * 2}k",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", "48000",
            "-movflags", "+faststart",
            str(out),
        ],
        check=True, timeout=300,
    )
    return out


def send_photo(
    image_path: str | Path,
    caption: str = "",
    *,
    as_document: bool = False,
    chat_id: int | str | None = None,
    reply_to: int | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    temps: list[Path] = []
    try:
        token, target = _load_credentials(chat_id)
        p, is_tmp = resolve_media_path(image_path)
        if is_tmp:
            temps.append(p)

        if as_document:
            return send_document(p, caption=caption, chat_id=target, reply_to=reply_to)

        send_p, comp_tmp = _compress_photo_if_needed(p)
        if comp_tmp:
            temps.append(send_p)

        fields: list[tuple[str, str]] = [
            ("chat_id", target),
            ("photo", f"@{send_p}"),
        ]
        if caption:
            fields.append(("caption", caption[:1000]))
        if reply_to:
            fields.append(("reply_to_message_id", str(reply_to)))

        resp = _curl_telegram(token, "sendPhoto", fields, timeout=90)
        mid = (resp.get("result") or {}).get("message_id")
        meta = {"ok": True, "kind": "photo", "path": str(p), "message_id": mid, "chat_id": target}
        return True, f"Sent photo '{p.name}' to Telegram (message_id={mid}).", meta
    except Exception as exc:
        return False, f"Telegram photo send failed: {exc}", {"ok": False, "error": str(exc)}
    finally:
        for t in temps:
            t.unlink(missing_ok=True)


def send_video(
    video_path: str | Path,
    caption: str = "",
    *,
    as_document: bool = False,
    auto_compress: bool = True,
    chat_id: int | str | None = None,
    reply_to: int | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    temps: list[Path] = []
    try:
        token, target = _load_credentials(chat_id)
        p, is_tmp = resolve_media_path(video_path)
        if is_tmp:
            temps.append(p)

        w, h, dur = _probe_video(p)
        send_p = p
        compressed = False

        if send_p.stat().st_size > MAX_BOT_FILE_BYTES:
            if not auto_compress:
                mb = send_p.stat().st_size / (1024 * 1024)
                raise RuntimeError(f"Video is {mb:.1f} MB (exceeds Telegram 50 MB Bot API limit); enable auto_compress=True.")
            send_p = _compress_video_for_telegram(p, dur)
            temps.append(send_p)
            w, h, dur = _probe_video(send_p)
            compressed = True

        if as_document:
            return send_document(send_p, caption=caption, chat_id=target, reply_to=reply_to)

        thumb = _make_video_thumbnail(send_p, dur)
        if thumb:
            temps.append(thumb)

        fields: list[tuple[str, str]] = [
            ("chat_id", target),
            ("video", f"@{send_p}"),
            ("supports_streaming", "true"),
        ]
        if w > 0:
            fields.append(("width", str(w)))
        if h > 0:
            fields.append(("height", str(h)))
        if dur > 0:
            fields.append(("duration", str(dur)))
        if thumb:
            fields.append(("thumbnail", f"@{thumb}"))
        if caption:
            fields.append(("caption", caption[:1000]))
        if reply_to:
            fields.append(("reply_to_message_id", str(reply_to)))

        resp = _curl_telegram(token, "sendVideo", fields, timeout=240)
        mid = (resp.get("result") or {}).get("message_id")
        mb = send_p.stat().st_size / (1024 * 1024)
        note = " (auto-compressed for Telegram 50 MB limit)" if compressed else ""
        meta = {
            "ok": True,
            "kind": "video",
            "path": str(p),
            "size_mb": round(mb, 2),
            "width": w,
            "height": h,
            "duration": dur,
            "compressed": compressed,
            "message_id": mid,
            "chat_id": target,
        }
        return True, f"Sent video '{p.name}' ({mb:.1f} MB{note}) to Telegram (message_id={mid}).", meta
    except Exception as exc:
        return False, f"Telegram video send failed: {exc}", {"ok": False, "error": str(exc)}
    finally:
        for t in temps:
            t.unlink(missing_ok=True)


def send_audio(
    audio_path: str | Path,
    caption: str = "",
    *,
    as_voice: bool = False,
    chat_id: int | str | None = None,
    reply_to: int | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    temps: list[Path] = []
    try:
        token, target = _load_credentials(chat_id)
        p, is_tmp = resolve_media_path(audio_path)
        if is_tmp:
            temps.append(p)

        send_p = p
        method = "sendAudio"
        field_name = "audio"
        if as_voice:
            method = "sendVoice"
            field_name = "voice"
            if p.suffix.lower() not in {".ogg", ".oga", ".opus"}:
                fd, tmp = tempfile.mkstemp(prefix="jarvis_tg_voice_", suffix=".ogg")
                os.close(fd)
                ogg = Path(tmp)
                subprocess.run(
                    [FFMPEG, "-y", "-loglevel", "error", "-i", str(p), "-c:a", "libopus", "-b:a", "48k", str(ogg)],
                    check=True, timeout=60,
                )
                send_p = ogg
                temps.append(ogg)

        fields: list[tuple[str, str]] = [
            ("chat_id", target),
            (field_name, f"@{send_p}"),
        ]
        if caption:
            fields.append(("caption", caption[:1000]))
        if reply_to:
            fields.append(("reply_to_message_id", str(reply_to)))

        resp = _curl_telegram(token, method, fields, timeout=120)
        mid = (resp.get("result") or {}).get("message_id")
        meta = {"ok": True, "kind": "voice" if as_voice else "audio", "path": str(p), "message_id": mid, "chat_id": target}
        return True, f"Sent {'voice note' if as_voice else 'audio'} '{p.name}' to Telegram (message_id={mid}).", meta
    except Exception as exc:
        return False, f"Telegram audio send failed: {exc}", {"ok": False, "error": str(exc)}
    finally:
        for t in temps:
            t.unlink(missing_ok=True)


def send_document(
    file_path: str | Path,
    caption: str = "",
    *,
    chat_id: int | str | None = None,
    reply_to: int | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    temps: list[Path] = []
    try:
        token, target = _load_credentials(chat_id)
        p, is_tmp = resolve_media_path(file_path)
        if is_tmp:
            temps.append(p)
        if p.stat().st_size > MAX_BOT_FILE_BYTES:
            mb = p.stat().st_size / (1024 * 1024)
            raise RuntimeError(f"File '{p.name}' is {mb:.1f} MB (exceeds Telegram 50 MB Bot API limit).")
        fields: list[tuple[str, str]] = [
            ("chat_id", target),
            ("document", f"@{p}"),
        ]
        if caption:
            fields.append(("caption", caption[:1000]))
        if reply_to:
            fields.append(("reply_to_message_id", str(reply_to)))
        resp = _curl_telegram(token, "sendDocument", fields, timeout=240)
        mid = (resp.get("result") or {}).get("message_id")
        meta = {"ok": True, "kind": "document", "path": str(p), "message_id": mid, "chat_id": target}
        return True, f"Sent document '{p.name}' to Telegram (message_id={mid}).", meta
    except Exception as exc:
        return False, f"Telegram document send failed: {exc}", {"ok": False, "error": str(exc)}
    finally:
        for t in temps:
            t.unlink(missing_ok=True)


def send_media(
    paths: str | Path | Iterable[str | Path],
    caption: str = "",
    *,
    kind: str = "auto",
    as_document: bool = False,
    auto_compress: bool = True,
    chat_id: int | str | None = None,
    reply_to: int | None = None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Send one or more photos, videos, audio files, or documents to the user's Telegram chat."""
    if isinstance(paths, (str, Path)):
        items = [paths]
    else:
        items = list(paths)
    if not items:
        return False, "No media paths provided.", []

    results: list[dict[str, Any]] = []
    messages: list[str] = []
    all_ok = True

    for idx, item in enumerate(items):
        cap = caption if idx == 0 else ""
        try:
            resolved, is_tmp = resolve_media_path(item)
        except Exception as exc:
            all_ok = False
            messages.append(f"Failed '{item}': {exc}")
            results.append({"ok": False, "path": str(item), "error": str(exc)})
            continue

        try:
            k = detect_kind(resolved) if kind == "auto" else kind.lower()
            if as_document or k == "document":
                ok, msg, meta = send_document(resolved, caption=cap, chat_id=chat_id, reply_to=reply_to)
            elif k == "photo":
                ok, msg, meta = send_photo(resolved, caption=cap, chat_id=chat_id, reply_to=reply_to)
            elif k == "video":
                ok, msg, meta = send_video(resolved, caption=cap, auto_compress=auto_compress, chat_id=chat_id, reply_to=reply_to)
            elif k in ("voice", "audio"):
                ok, msg, meta = send_audio(resolved, caption=cap, as_voice=(k == "voice"), chat_id=chat_id, reply_to=reply_to)
            else:
                ok, msg, meta = send_document(resolved, caption=cap, chat_id=chat_id, reply_to=reply_to)
            if not ok:
                all_ok = False
            messages.append(msg)
            results.append(meta)
        finally:
            if is_tmp:
                resolved.unlink(missing_ok=True)

    return all_ok, "\n".join(messages), results
