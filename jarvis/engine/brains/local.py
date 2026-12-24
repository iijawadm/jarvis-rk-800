"""Local fallback brain: Ollama /api/chat with native tool calling + streaming fallback.

Supports ALL installed Ollama models:
- If the active model supports native tool calling (`tools`), Jarvis gives it real
  desktop & browser DevTools tools (Vivaldi CDP, apps, sysinfo, volume, files, images)
  and runs a bounded, safe multi-step tool loop.
- If a model does not support tools (HTTP 400 from Ollama), LocalBrain caches that
  capability and seamlessly falls back to standard streaming `/api/chat` with zero error.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from ... import logging as rklog
from .opencode import Reply

MAX_TOOL_ROUNDS = 4


class LocalBrain:
    def __init__(self, cfg: dict, log: rklog.ActionLog | None = None):
        self.cfg = cfg
        self.log = log
        self._sem = threading.Semaphore(max(1, int(cfg.get("local", {}).get("max_concurrent", 1))))
        self._no_tools_models: set[str] = set()

    # ------------------------------------------------------------------
    @property
    def model(self) -> str:
        return self.cfg.get("local", {}).get("model", "qwen3-vl:4b")

    @property
    def url(self) -> str:
        return self.cfg.get("local", {}).get("url", "http://127.0.0.1:11434").rstrip("/")

    def tools_enabled(self) -> bool:
        return bool(self.cfg.get("local", {}).get("tools_enabled", True))

    def list_models(self, timeout: float = 2.0) -> list[str]:
        try:
            with urllib.request.urlopen(f"{self.url}/api/tags", timeout=timeout) as r:
                data = json.loads(r.read().decode())
            return [m.get("name", "") for m in data.get("models", []) if m.get("name")]
        except Exception:
            return []

    def health(self, timeout: float = 2.0) -> tuple[bool, str]:
        try:
            with urllib.request.urlopen(f"{self.url}/api/tags", timeout=timeout) as r:
                data = json.loads(r.read().decode())
            names = [m.get("name", "") for m in data.get("models", [])]
            if any(n == self.model or n.startswith(self.model.split(":")[0]) for n in names):
                return True, f"ollama up, {self.model} available"
            return True, f"ollama up, but {self.model} is not installed"
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            return False, f"ollama unreachable: {exc}"

    def loaded(self) -> list[dict]:
        try:
            with urllib.request.urlopen(f"{self.url}/api/ps", timeout=2) as r:
                return json.loads(r.read().decode()).get("models", [])
        except Exception:
            return []

    def _options(self) -> dict[str, Any]:
        cfg = self.cfg.get("local", {})
        options: dict[str, Any] = {
            "num_ctx": int(cfg.get("num_ctx", 4096)),
            "temperature": 0.6,
            "top_p": 0.9,
        }
        if cfg.get("device") == "cpu":
            options["num_thread"] = int(cfg.get("num_thread", 6))
            options["num_gpu"] = 0
        return options

    # ------------------------------------------------------------------
    def _post_json(self, payload: dict, timeout: float) -> tuple[int, dict | None, str]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.url}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return resp.status, json.loads(body), ""
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            return exc.code, None, err_body or str(exc)
        except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
            return 0, None, f"{type(exc).__name__}: {exc}"

    def _ask_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], str],
        timeout: float,
        cancel: threading.Event | None,
        started: float,
    ) -> tuple[str, Reply | None]:
        """Returns ('ok', Reply) | ('no_tools', None) | ('fail', Reply)."""
        cfg = self.cfg.get("local", {})
        options = self._options()
        used_tools: list[str] = []

        for _round in range(MAX_TOOL_ROUNDS):
            if cancel is not None and cancel.is_set():
                return "fail", Reply(ok=False, source="local", error="cancelled",
                                     latency_total=time.monotonic() - started)
            remaining = max(5.0, timeout - (time.monotonic() - started))
            payload = {
                "model": self.model,
                "messages": messages,
                "tools": tools,
                "stream": False,
                "think": False,
                "keep_alive": cfg.get("keep_alive", "168h"),
                "options": options,
            }
            code, data, err = self._post_json(payload, timeout=remaining)
            if code == 400 and "tool" in err.lower():
                # Model does not support Ollama native tool calling; remember and fall back
                self._no_tools_models.add(self.model)
                return "no_tools", None
            if code != 200 or not isinstance(data, dict):
                return "fail", Reply(ok=False, source="local", error=f"ollama error: {err[:300]}",
                                     latency_total=time.monotonic() - started)
            if data.get("error"):
                if "tool" in str(data["error"]).lower():
                    self._no_tools_models.add(self.model)
                    return "no_tools", None
                return "fail", Reply(ok=False, source="local", error=str(data["error"]))

            msg = data.get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                text = str(msg.get("content") or "").strip()
                elapsed = time.monotonic() - started
                if not text:
                    return "fail", Reply(ok=False, source="local", error="empty response",
                                         latency_total=elapsed)
                if self.log:
                    self.log.write(
                        "brain_local", category="brain", result="ok", source="local",
                        params={"chars": len(text), "model": self.model, "tools": used_tools},
                        verified=f"{elapsed:.2f}s",
                    )
                return "ok", Reply(
                    text=text, ok=True, source="local",
                    latency_total=elapsed, latency_first=elapsed,
                    extra={"tools": used_tools},
                )

            # Append assistant message with tool calls, then execute each call
            messages.append(msg)
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        args = {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = {}
                used_tools.append(name)
                result_text = tool_executor(name, args)
                messages.append({
                    "role": "tool",
                    "tool_name": name,
                    "content": str(result_text)[:1600],
                })

        # Exhausted tool rounds — ask for final concise spoken summary without tools
        remaining = max(5.0, timeout - (time.monotonic() - started))
        code, data, err = self._post_json(
            {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": False,
                "keep_alive": cfg.get("keep_alive", "168h"),
                "options": options,
            },
            timeout=remaining,
        )
        elapsed = time.monotonic() - started
        if code == 200 and isinstance(data, dict):
            text = str((data.get("message") or {}).get("content") or "").strip()
            if text:
                return "ok", Reply(
                    text=text, ok=True, source="local",
                    latency_total=elapsed, latency_first=elapsed,
                    extra={"tools": used_tools},
                )
        return "fail", Reply(ok=False, source="local", error=err or "tool loop incomplete",
                             latency_total=elapsed)

    # ------------------------------------------------------------------
    def ask(
        self,
        prompt: str,
        *,
        system: str | None = None,
        timeout: float | None = None,
        cancel: threading.Event | None = None,
        on_partial: Callable[[str], None] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
    ) -> Reply:
        cfg = self.cfg.get("local", {})
        timeout = float(timeout or cfg.get("timeout", 60))
        options = self._options()

        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        if not self._sem.acquire(timeout=5):
            return Reply(ok=False, source="local", error="local model busy")

        started = time.monotonic()
        try:
            # Try native Ollama tool calling first when enabled and model supports it
            if (
                tools
                and tool_executor is not None
                and self.tools_enabled()
                and self.model not in self._no_tools_models
            ):
                status, reply = self._ask_with_tools(
                    list(messages),
                    tools=tools,
                    tool_executor=tool_executor,
                    timeout=timeout,
                    cancel=cancel,
                    started=started,
                )
                if status != "no_tools" and reply is not None:
                    return reply

            # Standard streaming /api/chat fallback
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "think": False,
                "keep_alive": cfg.get("keep_alive", "168h"),
                "options": options,
            }
            data = json.dumps(payload).encode()
            req = urllib.request.Request(
                f"{self.url}/api/chat", data=data,
                headers={"Content-Type": "application/json"}, method="POST",
            )

            first = 0.0
            chunks: list[str] = []
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw in resp:
                    if cancel is not None and cancel.is_set():
                        return Reply(ok=False, source="local", error="cancelled",
                                     latency_total=time.monotonic() - started)
                    if time.monotonic() - started > timeout:
                        return Reply(ok=False, source="local", error="timeout",
                                     latency_total=time.monotonic() - started)
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("error"):
                        return Reply(ok=False, source="local", error=str(event["error"]))
                    msg = event.get("message") or {}
                    piece = msg.get("content") or ""
                    if piece:
                        if not chunks:
                            first = time.monotonic() - started
                        chunks.append(piece)
                        if on_partial:
                            try:
                                on_partial(piece)
                            except Exception:
                                pass
                    if event.get("done"):
                        break
        except urllib.error.URLError as exc:
            return Reply(ok=False, source="local", error=f"ollama error: {exc}")
        except (OSError, TimeoutError) as exc:
            return Reply(ok=False, source="local", error=f"{type(exc).__name__}: {exc}")
        finally:
            self._sem.release()

        elapsed = time.monotonic() - started
        text = "".join(chunks).strip()
        if not text:
            if self.log:
                self.log.write("brain_local", category="brain", result="fail",
                               error="empty response", source="local")
            return Reply(ok=False, source="local", error="empty response", latency_total=elapsed)

        if self.log:
            self.log.write("brain_local", category="brain", result="ok", source="local",
                           params={"chars": len(text), "model": self.model},
                           verified=f"{elapsed:.2f}s")
        return Reply(text=text, ok=True, source="local",
                     latency_total=elapsed, latency_first=first or elapsed)
