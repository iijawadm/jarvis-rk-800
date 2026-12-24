"""Priority 1: OpenCode Free AI models (rotates automatically across all configured free models)."""
from __future__ import annotations

from .opencode import AGENT, DEFAULT_FREE_MODELS, OpenCodeBrain, Reply, scrub

__all__ = ["AGENT", "DEFAULT_FREE_MODELS", "Reply", "MimoBrain", "scrub"]


class MimoBrain(OpenCodeBrain):
    source = "mimo"
    event_name = "brain_mimo"
    model_key = "mimo_model"
    model_default = "opencode/nemotron-3.5-lightning-free"
    models_list_key = "opencode_free_models"
    timeout_key = "mimo_timeout"
    timeout_default = 18.0
    cooldown_key = "mimo_cooldown"
    cooldown_default = 300.0
