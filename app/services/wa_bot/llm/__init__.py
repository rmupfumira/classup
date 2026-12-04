"""LLM port and its adapters (design §20, §21).

``build_client(cfg)`` is the only place the AI engine gets a model client
from. Production always gets the Anthropic adapter. ``WA_LLM_PROVIDER=
ollama`` selects the local-model adapter, for development and model
evaluation only: settings refuse it outside local development
(``config.check_llm_provider``) and this module checks again, so a
misconfigured deployed process can never send a turn to a local server.
"""

from __future__ import annotations

import dataclasses


class ProviderNotAllowedError(RuntimeError):
    pass


def _ollama_allowed() -> bool:
    from app.config import settings

    return (settings.wa_llm_provider == "ollama" and settings.app_env == "development"
            and not settings.railway_environment)


def effective_config(cfg):
    """The AI config the engine runs with: the saved one, or — on a local
    development run with ``WA_LLM_PROVIDER=ollama`` — the same caps with
    provider ``ollama``, the local model and no API key (the Anthropic key
    is never handed to the local adapter)."""
    from app.config import settings

    if cfg is None or settings.wa_llm_provider != "ollama":
        return cfg
    if not _ollama_allowed():
        raise ProviderNotAllowedError("WA_LLM_PROVIDER=ollama outside local development")
    return dataclasses.replace(cfg, provider="ollama", model=settings.ollama_model, api_key="")


def build_client(cfg):
    """An ``LLMClient`` for ``cfg`` (see ``effective_config``)."""
    if getattr(cfg, "provider", "anthropic") == "ollama":
        if not _ollama_allowed():
            raise ProviderNotAllowedError("WA_LLM_PROVIDER=ollama outside local development")
        from app.config import settings
        from app.services.wa_bot.llm.ollama import OllamaLLM

        return OllamaLLM(base_url=settings.ollama_base_url, model=cfg.model,
                         num_ctx=settings.ollama_num_ctx, timeout_s=settings.ollama_timeout_s,
                         think=settings.ollama_think, trace_path=settings.ollama_trace_file)
    from app.services.wa_bot.llm.anthropic import AnthropicLLM

    return AnthropicLLM(api_key=cfg.api_key, model=cfg.model)
