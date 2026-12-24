"""Priority 2: Free-LLM Router's fast auto model through OpenCode.

This is a real configured free provider (`free-llm/auto:fast`). It inherits the
same strict timeout, cooldown, cancellation and credential scrubbing behaviour
as the primary MiMo brain. It never reads the router's local API key.
"""
from __future__ import annotations

from .opencode import OpenCodeBrain


class AutoRouterBrain(OpenCodeBrain):
    source = "free_llm"
    event_name = "brain_free_llm"
    model_key = "auto_router_model"
    model_default = "free-llm/auto:fast"
    timeout_key = "auto_router_timeout"
    timeout_default = 15.0
    cooldown_key = "auto_router_cooldown"
    cooldown_default = 300.0

    def enabled(self) -> bool:
        return (
            bool(self.cfg.get("brain", {}).get("auto_router_enabled", True))
            and super().enabled()
        )


# Descriptive alias for settings/status code.
FreeLlmBrain = AutoRouterBrain

__all__ = ["AutoRouterBrain", "FreeLlmBrain"]
