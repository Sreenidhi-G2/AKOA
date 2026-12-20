from __future__ import annotations

from typing import Any

from .config import AgentConfig


def make_llm(cfg: AgentConfig) -> Any:
    """Qwen3 via Ollama. Swapping providers = returning another LangChain chat model here."""
    from langchain_ollama import ChatOllama

    return ChatOllama(
        model=cfg.model,
        base_url=cfg.ollama_url,
        num_ctx=cfg.num_ctx,
        temperature=cfg.temperature,
        reasoning=cfg.think,
        keep_alive="30m",
    )
