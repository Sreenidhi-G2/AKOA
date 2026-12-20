"""Loading the tools the agent may use, as the logged-in user.

Each run opens its own MCP session carrying that user's token, so the backend's role checks and audit
trail apply to the agent exactly as they do to the user. Nothing is cached between users.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Protocol

from .config import AgentConfig


class ToolProvider(Protocol):
    def open(self, token: str | None) -> "AsyncContextManager[list[Any]]": ...  # noqa: F821


def tier_of(tool: Any) -> str | None:
    meta = (getattr(tool, "metadata", None) or {}).get("_meta") or {}
    return meta.get("tier")


def filter_tools(tools: list[Any], allowed_tiers: tuple[str, ...]) -> list[Any]:
    """Default deny: a tool with no declared tier, or a higher tier than allowed, is never offered to the model."""
    return [t for t in tools if tier_of(t) in allowed_tiers]


class McpToolProvider:
    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg

    def _connection(self, token: str | None) -> dict[str, Any]:
        cfg = self.cfg
        if cfg.mcp_transport == "http":
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return {"transport": "streamable_http", "url": cfg.mcp_http_url, "headers": headers}
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "TEMP", "TMP")}
        env["AKOA_API_URL"] = cfg.api_url
        env["PYTHONPATH"] = cfg.mcp_dir
        if token:
            env["AKOA_API_TOKEN"] = token
        return {"transport": "stdio", "command": cfg.mcp_python, "args": ["-m", "akoa_mcp"], "env": env, "cwd": cfg.mcp_dir}

    @asynccontextmanager
    async def open(self, token: str | None) -> AsyncIterator[list[Any]]:
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools

        client = MultiServerMCPClient({"akoa": self._connection(token)})
        async with client.session("akoa") as session:
            tools = await load_mcp_tools(session)
            yield filter_tools(tools, self.cfg.allowed_tiers)
