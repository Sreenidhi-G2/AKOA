from types import SimpleNamespace

import pytest

from akoa_agent.config import AgentConfig
from akoa_agent.runner import trim_history
from akoa_agent.tools import McpToolProvider, filter_tools, tier_of


def tool(name, tier=None):
    meta = {"_meta": {"tier": tier}} if tier else None
    return SimpleNamespace(name=name, metadata=meta)


def test_only_allowed_tiers_are_offered_and_undeclared_tiers_are_denied():
    tools = [tool("read", "T0"), tool("propose", "T1"), tool("execute", "T2"), tool("mystery"), tool("noisy", "t0")]
    assert [t.name for t in filter_tools(tools, ("T0",))] == ["read"]
    assert [t.name for t in filter_tools(tools, ("T0", "T1"))] == ["read", "propose"]
    assert tier_of(tool("x")) is None


def test_stdio_connection_carries_the_users_token_only_to_the_child_process():
    cfg = AgentConfig(api_url="http://b:1", mcp_dir="/m")
    c = McpToolProvider(cfg)._connection("TOK")
    assert c["transport"] == "stdio" and c["args"] == ["-m", "akoa_mcp"] and c["cwd"] == "/m"
    assert c["env"]["AKOA_API_TOKEN"] == "TOK" and c["env"]["AKOA_API_URL"] == "http://b:1"
    assert "TOK" not in " ".join(c["args"])
    assert "AKOA_API_TOKEN" not in McpToolProvider(cfg)._connection(None)["env"]


def test_http_connection_forwards_the_users_bearer_header():
    cfg = AgentConfig(mcp_transport="http", mcp_http_url="http://m:9/mcp")
    c = McpToolProvider(cfg)._connection("TOK")
    assert c == {"transport": "streamable_http", "url": "http://m:9/mcp", "headers": {"Authorization": "Bearer TOK"}}
    assert McpToolProvider(cfg)._connection(None)["headers"] == {}


def test_config_defaults_and_overrides():
    d = AgentConfig.from_env({})
    assert (d.model, d.num_ctx, d.think, d.max_tool_calls, d.allowed_tiers) == ("qwen3:8b", 16384, False, 6, ("T0",))
    c = AgentConfig.from_env({"AKOA_AGENT_MODEL": "qwen3:4b", "AKOA_AGENT_NUM_CTX": "8192", "AKOA_AGENT_THINK": "true", "AKOA_API_URL": "http://x:1/"})
    assert (c.model, c.num_ctx, c.think, c.api_url) == ("qwen3:4b", 8192, True, "http://x:1")


@pytest.mark.parametrize("env", [{"AKOA_AGENT_NUM_CTX": "abc"}, {"AKOA_AGENT_MAX_TOOL_CALLS": "0"}, {"AKOA_AGENT_MCP": "carrier-pigeon"}])
def test_bad_config_fails_fast(env):
    with pytest.raises(SystemExit):
        AgentConfig.from_env(env)


def test_history_keeps_recent_plain_text_only():
    h = [("user", "a\x00b"), ("assistant", "x" * 5000), ("user", "   "), ("assistant", "ok")]
    out = trim_history(h, 10)
    assert [m.type for m in out] == ["human", "ai", "ai"]
    assert out[0].content == "a b" and len(out[1].content) == 2000
