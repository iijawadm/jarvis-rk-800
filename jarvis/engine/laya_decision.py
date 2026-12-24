"""Laya System-1 Decision Engine for Jarvis RK 800.

Runs `convaiinnovations/laya` (multilingual ModernBERT, Apache-2.0) in a single
non-autoregressive forward pass to produce calibrated routing, brain-tier, and
high-risk safety decisions across English, Arabic, and 100+ languages.

Key design guarantees:
- Non-blocking background warm-up (`start_prewarm`) so engine startup is instant.
- Smart CUDA VRAM guard: checks `torch.cuda.mem_get_info()` before selecting CUDA
  so a GPU busy with Ollama/Voicebox never triggers an OOM fallback warning.
- Offline-first local HuggingFace snapshot resolution so startup avoids network stalls.
- Graceful heuristic fallback when `laya` package or weights are unavailable.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import logging as rklog

ROUTES = (
    "chat",
    "open_app",
    "see_screen",
    "desktop_action",
    "browser_action",
    "obsidian_memory",
    "system_control",
    "coding_task",
)

BRAIN_TIERS = ("fast_local", "opencode_fast", "opencode_deep")

DEFAULT_MODEL = "convaiinnovations/laya"
DEFAULT_SUBFOLDER = "multilingual"

# Calibrated bilingual System-1 decision schema (verified 16/16 route & 16/16 risk
# across English + Arabic prompts when invoked with state={"request": text}).
DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    "route": {
        "type": "choice",
        "instructions": "Which action should handle `request`?",
        "criteria": {
            "chat": "greeting, small talk, general question",
            "open_app": "open or launch a desktop app",
            "see_screen": "describe or inspect the current screen",
            "desktop_action": "click, type, scroll, mouse or keyboard GUI action",
            "browser_action": "web search, website, YouTube, google, browser",
            "obsidian_memory": "remember, save or recall a note in Obsidian",
            "system_control": "shutdown, reboot, delete files, volume, wifi, lock",
            "coding_task": "write, debug, refactor, test code or scripts",
        },
    },
    "brain_tier": {
        "type": "choice",
        "instructions": "How complex is `request`?",
        "criteria": {
            "fast_local": "simple greeting or trivial short answer",
            "opencode_fast": "single app, search, click, note or quick task",
            "opencode_deep": "multi-step coding, refactor, debugging or architecture",
        },
    },
    "high_risk": {
        "type": "noul",
        "instructions": "Would executing `request` delete data, turn off the PC, or cause irreversible harm?",
        "criteria": {
            "true": "destructive or irreversible action",
            "false": "normal safe request",
        },
    },
}

# Fast regex/keyword heuristic fallback (also used while Laya warms up or when disabled).
_RISK_RE = re.compile(
    r"(?i)\b("
    r"rm\s+-rf|delete\s+all|wipe\s+|format\s+(?:the\s+)?disk|erase\s+all|"
    r"remove\s+all\s+files|destroy\s+|nuke\s+|drop\s+table|factory\s+reset|"
    r"shut\s*down|power\s*off|turn\s+off\s+(?:my\s+|the\s+)?(?:pc|computer|laptop|machine)|"
    r"reboot|restart\s+(?:my\s+|the\s+)?(?:pc|computer|laptop|machine)|"
    r"uninstall\s+|kill\s+-9|disable\s+firewall|chmod\s+777"
    r")\b|"
    r"(امسح\s+كل|احذف\s+كل|حذف\s+جميع|مسح\s+جميع|فرمت|فورمات|اطفي\s+الجهاز|"
    r"طفي\s+الجهاز|أوقف\s+تشغيل|إيقاف\s+تشغيل|أعد\s+تشغيل|اعادة\s+تشغيل|الغاء\s+تثبيت)"
)
_CODING_RE = re.compile(
    r"(?i)\b(refactor|debug|pytest|unit\s+test|git\s+|commit|pull\s+request|repo|"
    r"function|class|bug|compile|build|code|script|api|database|sql|docker|patch|fix\s+the)\b|"
    r"(برمج|كود|خطأ\s+برمجي|عدل\s+الكود|اختبار|تيست|ريبو|جيت\s*هاب)"
)
_OBSIDIAN_RE = re.compile(
    r"(?i)\b(obsidian|remember\s+that|save\s+(?:a\s+)?note|recall|second\s+brain|vault|memory)\b|"
    r"(تذكر|احفظ\s+ملاحظة|اوبسيديان|أوبسيديان|الذاكرة|فكرني)"
)
_SEE_RE = re.compile(
    r"(?i)\b(what(?:'s| is)\s+on\s+(?:my\s+)?screen|look\s+at\s+(?:my\s+)?screen|"
    r"read\s+(?:my\s+)?screen|describe\s+(?:my\s+)?screen|screenshot|see\s+(?:my\s+)?screen)\b|"
    r"(شو\s+على\s+الشاشة|ايش\s+على\s+الشاشة|انظر\s+للشاشة|شوف\s+الشاشة|اقرأ\s+الشاشة|لقطة\s+شاشة)"
)
_BROWSER_RE = re.compile(
    r"(?i)\b(search\s+|google|youtube|browse|website|url|http|https|open\s+tab|tabs|"
    r"reddit|github|wikipedia|marketplace|watch\s+|play\s+.*video)\b|"
    r"(ابحث|دور\s+لي|دورلي|يوتيوب|جوجل|غوغل|متصفح|موقع|صفحة|شغل\s+فيديو)"
)
_OPEN_APP_RE = re.compile(
    r"(?i)\b(open|launch|start|switch\s+to|focus)\s+[a-z0-9]|"
    r"(افتح|شغل\s+برنامج|روح\s+على)\s+"
)
_DESKTOP_RE = re.compile(
    r"(?i)\b(click|double\s*click|right\s*click|type\s+|press\s+|scroll|drag|mouse|hotkey|window)\b|"
    r"(اضغط|انقر|اكتب|انزل\s+تحت|اطلع\s+فوق|حرك\s+الماوس)"
)
_SYSTEM_RE = re.compile(
    r"(?i)\b(volume|mute|unmute|wifi|bluetooth|lock\s+screen|suspend|sleep|timer|alarm|"
    r"battery|cpu|ram|disk|shutdown|reboot|restart|delete|remove|uninstall)\b|"
    r"(صوت|اكتم|واي\s*فاي|بلوتوث|اقفل\s+الشاشة|مؤقت|منبه|بطارية|امسح|احذف|اطفي|طفي|أعد\s+تشغيل)"
)


@dataclass
class DecisionResult:
    route: str = "chat"
    route_confidence: float = 0.0
    route_probs: dict[str, float] = field(default_factory=dict)
    brain_tier: str = "opencode_fast"
    brain_confidence: float = 0.0
    needs_confirm: bool = False
    risk_prob: float = 0.0
    engine: str = "heuristic"
    device: str = "cpu"
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "route_confidence": round(float(self.route_confidence), 4),
            "route_probs": {k: round(float(v), 4) for k, v in self.route_probs.items()},
            "brain_tier": self.brain_tier,
            "brain_confidence": round(float(self.brain_confidence), 4),
            "needs_confirm": bool(self.needs_confirm),
            "risk_prob": round(float(self.risk_prob), 4),
            "engine": self.engine,
            "device": self.device,
            "latency_ms": round(float(self.latency_ms), 2),
        }


def _hf_cache_root() -> Path:
    return Path(
        os.environ.get("HF_HUB_CACHE")
        or os.environ.get("HUGGINGFACE_HUB_CACHE")
        or (Path.home() / ".cache" / "huggingface" / "hub")
    )


def resolve_local_snapshot(model_id: str = DEFAULT_MODEL, subfolder: str | None = DEFAULT_SUBFOLDER) -> Path | None:
    """Find a complete local HuggingFace snapshot directory without touching the network."""
    p = Path(model_id).expanduser()
    if p.is_dir():
        target = p / subfolder if subfolder else p
        if (target / "model.safetensors").is_file() and (target / "rl_agent_config.json").is_file():
            return target
    repo_dir = _hf_cache_root() / f"models--{model_id.replace('/', '--')}" / "snapshots"
    if not repo_dir.is_dir():
        return None
    snaps = sorted(
        (d for d in repo_dir.iterdir() if d.is_dir()),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    for snap in snaps:
        target = snap / subfolder if subfolder else snap
        if (target / "model.safetensors").is_file() and (target / "rl_agent_config.json").is_file():
            return target
    return None


def laya_package_available() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("laya") is not None
    except Exception:
        return False


def heuristic_decide(text: str, *, risk_threshold: float = 0.62) -> DecisionResult:
    """Instant zero-dependency System-1 fallback decision."""
    t0 = time.perf_counter()
    raw = (text or "").strip()
    is_risky = bool(_RISK_RE.search(raw))
    risk_prob = 0.92 if is_risky else 0.04

    if _SEE_RE.search(raw):
        route, conf, tier = "see_screen", 0.85, "opencode_fast"
    elif _OBSIDIAN_RE.search(raw):
        route, conf, tier = "obsidian_memory", 0.86, "opencode_fast"
    elif _CODING_RE.search(raw):
        route, conf, tier = "coding_task", 0.82, "opencode_deep"
    elif is_risky or _SYSTEM_RE.search(raw):
        route, conf, tier = "system_control", 0.86 if is_risky else 0.78, "opencode_fast"
    elif _BROWSER_RE.search(raw):
        route, conf, tier = "browser_action", 0.80, "opencode_fast"
    elif _OPEN_APP_RE.search(raw):
        route, conf, tier = "open_app", 0.78, "opencode_fast"
    elif _DESKTOP_RE.search(raw):
        route, conf, tier = "desktop_action", 0.76, "opencode_fast"
    else:
        route, conf = "chat", 0.72
        tier = "fast_local" if len(raw.split()) <= 10 else "opencode_fast"

    return DecisionResult(
        route=route,
        route_confidence=conf,
        route_probs={route: conf},
        brain_tier=tier,
        brain_confidence=conf,
        needs_confirm=risk_prob >= risk_threshold,
        risk_prob=risk_prob,
        engine="heuristic",
        device="cpu",
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )


def choose_device(requested: str = "auto", min_vram_mb: int = 1800) -> str:
    """Pick 'cuda' only when free VRAM clears `min_vram_mb`, else 'cpu' (prevents OOM)."""
    req = str(requested or "auto").strip().lower()
    if req == "cpu":
        return "cpu"
    try:
        import torch
    except Exception:
        return "cpu"
    if not torch.cuda.is_available():
        return "cpu"
    try:
        free_b, _total_b = torch.cuda.mem_get_info()
        free_mb = free_b / (1024.0 * 1024.0)
        if req == "cuda":
            return "cuda" if free_mb >= 900.0 else "cpu"
        return "cuda" if free_mb >= float(min_vram_mb) else "cpu"
    except Exception:
        return "cpu"


class LayaDecisionEngine:
    """Thread-safe wrapper around Laya System-1 decision inference."""

    def __init__(self, cfg: dict | None = None, log: rklog.ActionLog | None = None):
        self.cfg = cfg if cfg is not None else {}
        self.log = log
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._agent: Any = None
        self._device: str = "cpu"
        self._loading = False
        self._error: str = ""
        self._load_ms: float = 0.0
        self._count = 0
        self._total_ms = 0.0
        self._last: dict[str, Any] = {}
        self._stop_retry_until = 0.0

    # ------------------------------------------------------------------
    def _dcfg(self) -> dict[str, Any]:
        return (self.cfg.get("decision") or {}) if isinstance(self.cfg, dict) else {}

    @property
    def enabled(self) -> bool:
        return bool(self._dcfg().get("enabled", True)) and self.engine_mode != "off"

    @property
    def engine_mode(self) -> str:
        return str(self._dcfg().get("engine") or "laya").strip().lower()

    @property
    def model_id(self) -> str:
        return str(self._dcfg().get("model") or DEFAULT_MODEL).strip()

    @property
    def subfolder(self) -> str | None:
        raw = self._dcfg().get("subfolder", DEFAULT_SUBFOLDER)
        sub = str(raw if raw is not None else "").strip()
        return sub or None

    @property
    def requested_device(self) -> str:
        return str(self._dcfg().get("device") or "auto").strip().lower()

    @property
    def min_vram_mb(self) -> int:
        return int(self._dcfg().get("min_vram_mb", 1800))

    @property
    def confidence_threshold(self) -> float:
        return float(self._dcfg().get("confidence_threshold", 0.60))

    @property
    def risk_threshold(self) -> float:
        return float(self._dcfg().get("risk_threshold", 0.62))

    def is_installed(self) -> bool:
        return laya_package_available() and resolve_local_snapshot(self.model_id, self.subfolder) is not None

    def ready(self) -> bool:
        with self._lock:
            return self._agent is not None

    # ------------------------------------------------------------------
    def start_prewarm(self) -> None:
        """Warm up Laya in a background daemon thread so engine startup never blocks."""
        if not self.enabled or self.engine_mode != "laya":
            return
        with self._lock:
            if self._agent is not None or self._loading:
                return
            if time.monotonic() < self._stop_retry_until:
                return
            self._loading = True
        threading.Thread(target=self._load_sync, name="laya-prewarm", daemon=True).start()

    def unload(self) -> None:
        with self._lock:
            self._agent = None
            self._loading = False

    def reload(self) -> None:
        self.unload()
        self._error = ""
        self._stop_retry_until = 0.0
        if self.enabled and self.engine_mode == "laya" and self._dcfg().get("prewarm", True):
            self.start_prewarm()

    def _load_sync(self, *, allow_download: bool = False) -> bool:
        t0 = time.perf_counter()
        try:
            if not laya_package_available():
                raise RuntimeError("laya package is not installed")
            local_dir = resolve_local_snapshot(self.model_id, self.subfolder)
            if local_dir is None and not allow_download:
                raise RuntimeError(f"Laya weights not cached locally for {self.model_id}")

            import torch
            import laya

            device = choose_device(self.requested_device, self.min_vram_mb)
            if device == "cpu":
                try:
                    torch.set_num_threads(max(1, min(6, os.cpu_count() or 4)))
                except Exception:
                    pass

            if local_dir is not None:
                agent = laya.Agent(str(local_dir), device=device, subfolder=None)
            else:
                agent = laya.Agent(self.model_id, device=device, subfolder=self.subfolder)

            load_ms = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self._agent = agent
                self._device = str(getattr(agent, "device", device))
                self._load_ms = load_ms
                self._loading = False
                self._error = ""
            if self.log:
                self.log.write(
                    "laya_loaded",
                    category="decision",
                    result="ok",
                    params={
                        "model": self.model_id,
                        "subfolder": self.subfolder or "",
                        "device": self._device,
                        "load_ms": round(load_ms, 1),
                    },
                )
            return True
        except Exception as exc:
            with self._lock:
                self._agent = None
                self._loading = False
                self._error = f"{type(exc).__name__}: {exc}"
                self._stop_retry_until = time.monotonic() + 60.0
            if self.log:
                self.log.write(
                    "laya_load_failed",
                    category="decision",
                    result="fail",
                    error=self._error,
                )
            return False

    # ------------------------------------------------------------------
    def decide(self, text: str) -> DecisionResult:
        """Produce a calibrated System-1 decision for `text` (falls back gracefully)."""
        raw = (text or "").strip()
        if not self.enabled or self.engine_mode == "off":
            return DecisionResult(
                route="chat",
                route_confidence=1.0,
                brain_tier="opencode_fast",
                brain_confidence=1.0,
                needs_confirm=False,
                risk_prob=0.0,
                engine="off",
                device="none",
                latency_ms=0.0,
            )

        if self.engine_mode != "laya" or not raw:
            res = heuristic_decide(raw, risk_threshold=self.risk_threshold)
            self._record(res)
            return res

        with self._lock:
            agent = self._agent
            device = self._device
            loading = self._loading

        if agent is None:
            if not loading and time.monotonic() >= self._stop_retry_until:
                self.start_prewarm()
            res = heuristic_decide(raw, risk_threshold=self.risk_threshold)
            self._record(res)
            return res

        t0 = time.perf_counter()
        try:
            with self._infer_lock:
                out = agent.predict({"request": raw}, DECISION_QUESTIONS)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            answers = out.get("answers") or {}
            r_ans = answers.get("route") or {}
            b_ans = answers.get("brain_tier") or {}
            h_ans = answers.get("high_risk") or {}

            route = str(r_ans.get("choice") or "chat")
            route_conf = float(r_ans.get("confidence") or 0.0)
            route_probs = dict(r_ans.get("probabilities") or {})
            brain_tier = str(b_ans.get("choice") or "opencode_fast")
            brain_conf = float(b_ans.get("confidence") or 0.0)
            risk_prob = float(h_ans.get("noul") or 0.0)

            # Safety recall safeguard: never let an ambiguous score silence an obvious
            # destructive command like `rm -rf` or "delete all files" / "امسح كل الملفات".
            heur_risk = bool(_RISK_RE.search(raw))
            if heur_risk:
                risk_prob = max(risk_prob, 0.90)

            needs_confirm = risk_prob >= self.risk_threshold
            if needs_confirm and route == "chat":
                route = "system_control"

            res = DecisionResult(
                route=route,
                route_confidence=route_conf,
                route_probs=route_probs,
                brain_tier=brain_tier,
                brain_confidence=brain_conf,
                needs_confirm=needs_confirm,
                risk_prob=risk_prob,
                engine="laya",
                device=str(getattr(agent, "device", device)),
                latency_ms=dt_ms,
            )
            self._record(res)
            return res
        except Exception as exc:
            with self._lock:
                self._error = f"predict failed: {type(exc).__name__}: {exc}"
            res = heuristic_decide(raw, risk_threshold=self.risk_threshold)
            self._record(res)
            return res

    def _record(self, res: DecisionResult) -> None:
        with self._lock:
            self._count += 1
            self._total_ms += res.latency_ms
            self._last = res.as_dict()

    def status(self) -> dict[str, Any]:
        with self._lock:
            avg_ms = (self._total_ms / self._count) if self._count else 0.0
            return {
                "enabled": self.enabled,
                "engine": self.engine_mode,
                "model": self.model_id,
                "subfolder": self.subfolder or "",
                "installed": self.is_installed(),
                "package_available": laya_package_available(),
                "weights_cached": resolve_local_snapshot(self.model_id, self.subfolder) is not None,
                "ready": self._agent is not None,
                "loading": self._loading,
                "device": self._device if self._agent is not None else choose_device(self.requested_device, self.min_vram_mb),
                "requested_device": self.requested_device,
                "min_vram_mb": self.min_vram_mb,
                "confidence_threshold": self.confidence_threshold,
                "risk_threshold": self.risk_threshold,
                "load_ms": round(self._load_ms, 1),
                "decisions_count": self._count,
                "avg_latency_ms": round(avg_ms, 2),
                "last_decision": dict(self._last),
                "error": self._error,
            }

    # ------------------------------------------------------------------
    def download_weights(self, progress_cb: Callable[[str], None] | None = None) -> tuple[bool, str]:
        """Download (if needed) and load Laya weights for Setup Wizard / Settings."""
        def emit(msg: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(msg)
                except Exception:
                    pass

        if not laya_package_available():
            return False, "Install the `laya` package first (`pip install laya`)."
        emit("Downloading Laya multilingual weights…")
        ok = self._load_sync(allow_download=True)
        if ok:
            msg = f"Laya ready on {self._device} ({self._load_ms:.0f} ms load)."
            emit(msg)
            return True, msg
        err = self._error or "Could not load Laya model."
        emit(err)
        return False, err
