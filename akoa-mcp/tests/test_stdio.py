"""The real entry point, spawned as a subprocess exactly as the agent will spawn it."""
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from testkit import payload

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]


def params(url, token):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "HOME")}
    env.update({"AKOA_API_URL": url, "PYTHONPATH": str(ROOT)})
    if token:
        env["AKOA_API_TOKEN"] = token
    return StdioServerParameters(command=sys.executable, args=["-m", "akoa_mcp"], env=env, cwd=str(ROOT))


async def test_stdio_server_uses_the_token_its_parent_gave_it(backend, tokens):
    async with stdio_client(params(backend.url, tokens["view"])) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            assert len((await s.list_tools()).tools) == 14
            res = await s.call_tool("get_audit_log", {"limit": 50})
            assert {x["user_email"] for x in payload(res)["data"]["items"]} == {"view@akoa.dev"}
            svc = await s.call_tool("list_services", {})
            assert not svc.isError and payload(svc)["data"]["total"] == 3


async def test_stdio_server_without_a_token_is_refused_by_the_backend(backend):
    async with stdio_client(params(backend.url, None)) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("list_services", {})
            assert res.isError and "401" in res.content[0].text


def test_bad_configuration_fails_fast_with_a_clear_message():
    from akoa_mcp.config import Config

    with pytest.raises(SystemExit) as e:
        Config.from_env({"AKOA_MCP_TIMEOUT_S": "abc"})
    assert "AKOA_MCP_TIMEOUT_S" in str(e.value)
    with pytest.raises(SystemExit):
        Config.from_env({"AKOA_MCP_MAX_ITEMS": "0"})
    assert Config.from_env({"AKOA_API_URL": "http://x:1/"}).api_url == "http://x:1"
