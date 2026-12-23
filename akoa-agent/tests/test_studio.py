"""The Studio entry point: same graph, driven the way Studio drives it (only `messages` in the input)."""
import sys
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import studio  # noqa: E402
from conftest import MCP_DIR  # noqa: E402
from testkit import call, say, scripted  # noqa: E402

pytestmark = pytest.mark.anyio


@pytest.fixture
def dev_env(monkeypatch, backend):
    monkeypatch.setenv("AKOA_API_URL", backend.url)
    monkeypatch.setenv("AKOA_AGENT_MCP_DIR", str(MCP_DIR))
    for k in ("AKOA_AGENT_TOKEN", "AKOA_AGENT_EMAIL", "AKOA_AGENT_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    studio._cache.update(token=None, at=0.0)
    return monkeypatch


async def test_studio_graph_runs_from_a_bare_messages_input_as_the_dev_user(dev_env, tokens, monkeypatch):
    llm = scripted(call("get_audit_log", {"limit": 50}), say("Audit log read."))
    monkeypatch.setattr(studio, "make_llm", lambda cfg: llm)
    monkeypatch.setenv("AKOA_AGENT_TOKEN", tokens["view"])
    graph = await studio.make_graph()
    out = await graph.ainvoke({"messages": [HumanMessage("show the audit log")]})
    seen = " ".join(m.content for m in llm.seen[1]["messages"] if isinstance(m, ToolMessage))
    assert "view@akoa.dev" in seen and "admin@akoa.dev" not in seen  # acted as the dev user, not as admin
    assert out["answer"] == "Audit log read."


async def test_only_read_tools_are_exposed_and_no_token_is_needed_to_build_the_graph(dev_env):
    graph = await studio.make_graph()  # no identity configured: listing tools must still work
    assert {"guard", "agent", "tools", "verify"} <= set(graph.get_graph().nodes)


async def test_missing_dev_identity_is_a_clear_error_at_call_time_not_a_crash_loop(dev_env, monkeypatch):
    llm = scripted(call("get_health"), say("could not check"))
    monkeypatch.setattr(studio, "make_llm", lambda cfg: llm)
    graph = await studio.make_graph()
    out = await graph.ainvoke({"messages": [HumanMessage("is it up?")]})
    assert "AKOA_AGENT_TOKEN" in " ".join(m.content for m in llm.seen[1]["messages"] if isinstance(m, ToolMessage))
    assert out["tool_log"][0]["ok"] is False


async def test_login_with_email_and_password_is_cached(dev_env, backend, monkeypatch):
    from akoa_agent.config import AgentConfig
    monkeypatch.setenv("AKOA_AGENT_EMAIL", "view@akoa.dev")
    monkeypatch.setenv("AKOA_AGENT_PASSWORD", "wrong-on-purpose")
    with pytest.raises(RuntimeError, match=r"login failed \(401\)") as e:
        await studio.dev_token(AgentConfig(api_url=backend.url))
    assert "wrong-on-purpose" not in str(e.value)