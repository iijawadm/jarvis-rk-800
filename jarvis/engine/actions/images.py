"""On-demand AI image generation: Free Online Flux API + Lightweight Local SD-Turbo fallback.

Pipeline:
1. Refines any English or Arabic description into a crisp English prompt via Jarvis's Router
   (without polluting conversation history).
2. Priority 1 (Online): Pollinations.ai free Flux API (1024x1024, zero API key, zero VRAM).
3. Priority 2 (Local): `stabilityai/sd-turbo` fp16 (~2.58 GB disk, 4 steps) via diffusers.
   Automatically runs on GPU when VRAM is available (with CPU fallback so it never OOMs
   while Ollama is loaded) and unloads cleanly after each image so idle VRAM stays 0 MB.
4. Saves to ~/Pictures/Jarvis/, notifies the desktop, and opens the image.
"""
from __future__ import annotations

import gc
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import system

OUT_DIR = Path.home() / "Pictures" / "Jarvis"
POLLINATIONS_BASE = "https://image.pollinations.ai/prompt/"
DEFAULT_LOCAL_MODEL = "stabilityai/sd-turbo"

_LOCAL_LOCK = threading.Lock()


def _slug(text: str, max_len: int = 40) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (s[:max_len].strip("-")) or "image"


def refine_prompt(description: str, router=None, cancel: threading.Event | None = None) -> str:
    """Ask the configured AI router to refine an EN/AR request into a crisp English image prompt."""
    desc = str(description or "").strip()
    if not desc or router is None:
        return desc
    instruction = (
        "Rewrite the following image request into ONE concise, vivid English image-generation "
        "prompt (max 35 words). Output ONLY the prompt text, with no quotes, markdown, or explanation.\n"
        f"Request: {desc}"
    )
    try:
        reply = router.answer(instruction, lang="en", cancel=cancel, save_history=False)
        if reply.ok and reply.text.strip():
            refined = reply.text.strip().strip('"\'').splitlines()[0].strip()
            if len(refined) >= 6:
                return refined[:360]
    except Exception:
        pass
    return desc


def _generate_online(
    prompt: str,
    *,
    width: int = 1024,
    height: int = 1024,
    model: str = "flux",
    cancel: threading.Event | None = None,
) -> tuple[bool, bytes, str, str]:
    encoded = urllib.parse.quote(prompt, safe="")
    seed = int(time.time()) % 1000000
    url = (
        f"{POLLINATIONS_BASE}{encoded}"
        f"?width={int(width)}&height={int(height)}&model={urllib.parse.quote(model)}"
        f"&seed={seed}&nologo=true"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Jarvis-RK-800/1.0",
            "Accept": "image/jpeg,image/png,image/*,*/*;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            data = resp.read()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, b"", "", f"online image API error: {exc}"

    if cancel is not None and cancel.is_set():
        return False, b"", "", "cancelled"
    if not data or len(data) < 2048 or (ctype and "image" not in ctype):
        return False, b"", "", "online image API returned invalid image data"
    ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
    return True, data, ext, ""


def local_available() -> tuple[bool, str]:
    try:
        import diffusers  # noqa: F401
        import torch  # noqa: F401
    except ImportError as exc:
        return False, f"local image deps missing: {exc}"
    return True, f"diffusers ready ({DEFAULT_LOCAL_MODEL})"


def _generate_local(
    prompt: str,
    *,
    out_path: Path,
    model_id: str = DEFAULT_LOCAL_MODEL,
    steps: int = 4,
    size: int = 512,
    cancel: threading.Event | None = None,
) -> tuple[bool, str]:
    """Generate an image locally using lightweight SD-Turbo (fp16, ~2.58 GB)."""
    try:
        import torch
        from diffusers import AutoPipelineForText2Image
    except ImportError as exc:
        return False, f"Local image generation unavailable ({exc})."

    if cancel is not None and cancel.is_set():
        return False, "Cancelled."

    with _LOCAL_LOCK:
        pipe = None
        try:
            use_cuda = False
            free_gb = 0.0
            if torch.cuda.is_available():
                try:
                    free_bytes, _total = torch.cuda.mem_get_info()
                    free_gb = free_bytes / (1024 ** 3)
                    use_cuda = free_gb >= 2.6
                except Exception:
                    use_cuda = False

            dtype = torch.float16 if use_cuda else torch.float32
            load_kwargs: dict = {
                "torch_dtype": dtype,
                "safety_checker": None,
                "requires_safety_checker": False,
            }
            if use_cuda:
                load_kwargs["variant"] = "fp16"

            try:
                pipe = AutoPipelineForText2Image.from_pretrained(model_id, **load_kwargs)
            except Exception:
                # Fallback if variant="fp16" not present for a custom model
                load_kwargs.pop("variant", None)
                pipe = AutoPipelineForText2Image.from_pretrained(model_id, **load_kwargs)

            if hasattr(pipe, "enable_attention_slicing"):
                pipe.enable_attention_slicing()

            if use_cuda:
                pipe = pipe.to("cuda")
            else:
                pipe = pipe.to("cpu")

            if cancel is not None and cancel.is_set():
                return False, "Cancelled."

            result = pipe(
                prompt=prompt,
                num_inference_steps=max(1, min(8, int(steps))),
                guidance_scale=0.0,  # SD-Turbo uses guidance_scale=0.0
                width=int(size),
                height=int(size),
            )
            image = result.images[0]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            image.save(out_path, format="PNG")
            device_label = f"local GPU ({free_gb:.1f} GB free)" if use_cuda else "local CPU"
            return True, device_label
        except Exception as exc:
            return False, f"Local SD-Turbo failed: {type(exc).__name__}: {exc}"
        finally:
            if pipe is not None:
                del pipe
            gc.collect()
            try:
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass


def generate(
    description: str,
    *,
    router=None,
    width: int = 1024,
    height: int = 1024,
    model: str = "flux",
    prefer_local: bool = False,
    local_model: str = DEFAULT_LOCAL_MODEL,
    open_viewer: bool = True,
    cancel: threading.Event | None = None,
) -> tuple[bool, str, Path | None, str]:
    """Generate an image (online Pollinations Flux with local SD-Turbo fallback).

    Returns (ok, message, saved_path_or_None, final_prompt).
    """
    desc = str(description or "").strip()
    if len(desc) < 2:
        return False, "Please tell me what image you want me to generate.", None, ""

    prompt = refine_prompt(desc, router=router, cancel=cancel)
    if cancel is not None and cancel.is_set():
        return False, "Cancelled.", None, prompt

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    slug = _slug(prompt)

    out_path: Path | None = None
    backend_used = ""
    errors: list[str] = []

    order = ("local", "online") if prefer_local else ("online", "local")
    for backend in order:
        if cancel is not None and cancel.is_set():
            return False, "Cancelled.", None, prompt
        if backend == "online":
            ok, data, ext, err = _generate_online(
                prompt, width=width, height=height, model=model, cancel=cancel
            )
            if ok:
                out_path = OUT_DIR / f"jarvis-{ts}-{slug}{ext}"
                out_path.write_bytes(data)
                backend_used = "online (Pollinations Flux)"
                break
            errors.append(err)
        else:
            candidate = OUT_DIR / f"jarvis-{ts}-{slug}-local.png"
            ok, detail = _generate_local(
                prompt, out_path=candidate, model_id=local_model, cancel=cancel
            )
            if ok and candidate.is_file():
                out_path = candidate
                backend_used = detail
                break
            errors.append(detail)

    if out_path is None:
        return False, "Image generation failed: " + "; ".join(errors), None, prompt

    system.notify("Jarvis RK 800", f"Image ready ({backend_used}): {out_path.name}", "image-x-generic")

    if open_viewer:
        try:
            subprocess.Popen(
                ["xdg-open", str(out_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass

    return (
        True,
        f"Done ({backend_used}). Saved to Pictures/Jarvis/{out_path.name}.",
        out_path,
        prompt,
    )
