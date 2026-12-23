"""LangGraph Studio entry point (dev tool only).  `langgraph dev` loads `make_graph` from here.

Studio has no logged-in user, so the dev identity comes from env vars:
  AKOA_AGENT_TOKEN                       a JWT, or
  AKOA_AGENT_EMAIL + AKOA_AGENT_PASSWORD  (logs in for you; the token is cached ~10 min)
The agent still acts as that user: the backend's roles and audit apply. Nothing is written to disk.
"""
from __future__ import annotations

import os
import time
from typing import Any

import httpx
from langchain_core.tools import StructuredTool

from akoa_agent.config import AgentConfig
from akoa_agent.graph import build_graph
from akoa_agent.llm import make_llm
from akoa_agent.tools import McpToolProvider, filter_tools

_cache: dict[str, Any] = {"token": None, "at": 0.0}


async def dev_token(cfg: AgentConfig) -> str | None:
    if os.environ.get("AKOA_AGENT_TOKEN"):
        return os.environ["AKOA_AGENT_TOKEN"]
    email, password = os.environ.get("AKOA_AGENT_EMAIL"), os.environ.get("AKOA_AGENT_PASSWORD")
    if not (email and password):
        raise RuntimeError("Set AKOA_AGENT_TOKEN, or AKOA_AGENT_EMAIL and AKOA_AGENT_PASSWORD, before running `langgraph dev`.")
    if _cache["token"] and time.time() - _cache["at"] < 600:
        return _cache["token"]
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{cfg.api_url}/api/auth/login", json={"email": email, "password": password})
    if r.status_code != 200:
        raise RuntimeError(f"AKOA login failed ({r.status_code}). Is the backend running at {cfg.api_url}?")
    _cache.update(token=r.json()["access_token"], at=time.time())
    return _cache["token"]


def _proxy(spec: Any, cfg: AgentConfig) -> StructuredTool:
    """Studio keeps one graph for many runs, so each tool call opens its own short MCP session with a fresh token."""

    async def run(**kwargs: Any) -> Any:
        from langchain_mcp_adapters.tools import load_mcp_tools
        from langchain_mcp_adapters.client import MultiServerMCPClient

        token = await dev_token(cfg)
        client = MultiServerMCPClient({"akoa": McpToolProvider(cfg)._connection(token)})
        async with client.session("akoa") as session:
            live = {t.name: t for t in await load_mcp_tools(session)}
            return await live[spec.name].ainvoke(kwargs)

    return StructuredTool(name=spec.name, description=spec.description, args_schema=spec.args_schema,
                          coroutine=run, metadata=spec.metadata)


async def make_graph():
    cfg = AgentConfig.from_env(os.environ)
    async with McpToolProvider(cfg).open(None) as specs:  # listing tools needs no identity
        tools = [_proxy(t, cfg) for t in filter_tools(specs, cfg.allowed_tiers)]
    return build_graph(make_llm(cfg), tools, cfg)