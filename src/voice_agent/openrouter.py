"""OpenRouter LLM service for reasoning and tool-calling."""

from __future__ import annotations

import os

from pipecat.services.openai.llm import OpenAILLMService
from pipecat.utils.log_config import reset_llm_context_log_mode

from .config import load_local_environment

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_LLM_MODEL = "openrouter/free"

load_local_environment()


def require_openrouter_api_key() -> str:
    """Return the configured OpenRouter key or explain how to configure it."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Set OPENROUTER_API_KEY in .env or .env.local.")
    return api_key


def create_openrouter_llm(
    system_instruction: str | None = None,
) -> OpenAILLMService:
    """Create an OpenRouter chat service using the free-model router by default."""
    # Prevent Pipecat DEBUG logs from emitting complete private prompt context.
    os.environ["PIPECAT_LOG_LLM_CONTEXT"] = "off"
    reset_llm_context_log_mode()
    model = os.getenv("OPENROUTER_LLM_MODEL", OPENROUTER_LLM_MODEL).strip()
    if not model:
        raise RuntimeError("OPENROUTER_LLM_MODEL must not be empty.")
    if model != "openrouter/free" and not model.endswith(":free"):
        raise RuntimeError(
            "OPENROUTER_LLM_MODEL must be 'openrouter/free' or a free model ID "
            "ending in ':free'."
        )

    return OpenAILLMService(
        api_key=require_openrouter_api_key(),
        base_url=OPENROUTER_BASE_URL,
        settings=OpenAILLMService.Settings(
            model=model,
            system_instruction=system_instruction,
        ),
    )
