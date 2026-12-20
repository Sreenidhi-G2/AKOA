"""Settings, read from AKOA_AGENT_* / AKOA_API_URL environment variables."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AgentConfig:
    # model (Ollama)
    model: str = "qwen3:8b"
    ollama_url: str = "http://localhost:11434"
    num_ctx: int = 16384  # Ollama's default is much smaller and truncates silently, so always set it
    temperature: float = 0.2
    think: bool = False  # Qwen3 thinking mode: slow on a laptop, off by default
    # budgets
    max_tool_calls: int = 6
    max_llm_calls: int = 8
    run_timeout_s: float = 120.0
    tool_timeout_s: float = 25.0
    max_question_chars: int = 2000
    history_turns: int = 6
    tool_result_chars: int = 8000
    # tools
    allowed_tiers: tuple[str, ...] = ("T0",)  # T1 (propose) must be switched on deliberately
    api_url: str = "http://localhost:8100"
    mcp_transport: str = "stdio"  # "stdio" (spawn akoa_mcp per run) or "http"
    mcp_http_url: str = "http://127.0.0.1:8090/mcp"
    mcp_dir: str = field(default_factory=lambda: str(Path(__file__).resolve().parents[2] / "akoa-mcp"))
    mcp_python: str = field(default_factory=lambda: sys.executable)

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "AgentConfig":
        e = os.environ if env is None else env
        d = AgentConfig()

        def get(key, default, cast=str):
            raw = e.get(key)
            if raw in (None, ""):
                return default
            try:
                return cast(raw)
            except ValueError as exc:
                raise SystemExit(f"{key} is invalid: {raw!r}") from exc

        def flag(raw: str) -> bool:
            return raw.strip().lower() in ("1", "true", "yes", "on")

        cfg = AgentConfig(
            model=get("AKOA_AGENT_MODEL", d.model),
            ollama_url=get("AKOA_AGENT_OLLAMA_URL", d.ollama_url).rstrip("/"),
            num_ctx=get("AKOA_AGENT_NUM_CTX", d.num_ctx, int),
            temperature=get("AKOA_AGENT_TEMPERATURE", d.temperature, float),
            think=get("AKOA_AGENT_THINK", d.think, flag),
            max_tool_calls=get("AKOA_AGENT_MAX_TOOL_CALLS", d.max_tool_calls, int),
            max_llm_calls=get("AKOA_AGENT_MAX_LLM_CALLS", d.max_llm_calls, int),
            run_timeout_s=get("AKOA_AGENT_RUN_TIMEOUT_S", d.run_timeout_s, float),
            tool_timeout_s=get("AKOA_AGENT_TOOL_TIMEOUT_S", d.tool_timeout_s, float),
            api_url=get("AKOA_API_URL", d.api_url).rstrip("/"),
            mcp_transport=get("AKOA_AGENT_MCP", d.mcp_transport),
            mcp_http_url=get("AKOA_AGENT_MCP_URL", d.mcp_http_url),
            mcp_dir=get("AKOA_AGENT_MCP_DIR", d.mcp_dir),
        )
        if cfg.mcp_transport not in ("stdio", "http"):
            raise SystemExit("AKOA_AGENT_MCP must be 'stdio' or 'http'")
        for name in ("num_ctx", "max_tool_calls", "max_llm_calls", "run_timeout_s", "tool_timeout_s"):
            if getattr(cfg, name) <= 0:
                raise SystemExit(f"AKOA_AGENT_{name.upper()} must be positive")
        return cfg
