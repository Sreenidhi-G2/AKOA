"""Whose identity a tool call runs as, over the real streamable-HTTP transport."""
from types import SimpleNamespace

import pytest

from akoa_mcp.client import AkoaApi
from akoa_mcp.config import Config
from akoa_mcp.server import build_server, request_token
from testkit import Running, free_port
from testkit import payload

pytestmark = pytest.mark.anyio


def ctx_with(headers):
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))


def test_request_token_prefers_the_callers_header_then_falls_back_to_config():
    cfg = Config(api_token="CFG")
    assert request_token(ctx_with({"authorization": "Bearer USER"}), cfg) == "USER"
    assert request_token(ctx_with({"authorization": "bearer user2"}), cfg) == "user2"
    assert request_token(ctx_with({"authorization": "Basic abc"}), cfg) == "CFG"
    assert request_token(ctx_with({}), cfg) == "CFG"
    assert request_token(None, cfg) == "CFG"  # stdio: no HTTP request at all
    assert request_token(SimpleNamespace(request_context=SimpleNamespace(request=None)), cfg) == "CFG"
    assert request_token(None, Config()) is None


@pytest.fixture
def http_mcp(backend):
    cfg = Config(api_url=backend.url, api_token=None)  # no fallback identity: callers must bring their own
    server = build_server(AkoaApi(cfg), cfg)
    with Running(server.streamable_http_app(), free_port()) as srv:
        yield srv


async def _call(srv, token, name, args=None):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with streamablehttp_client(f"{srv.url}/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool(name, args or {})


async def test_each_caller_gets_only_what_their_own_role_allows(http_mcp, tokens):
    admin = payload(await _call(http_mcp, tokens["admin"], "get_audit_log", {"limit": 50}))["data"]["items"]
    viewer = payload(await _call(http_mcp, tokens["view"], "get_audit_log", {"limit": 50}))["data"]["items"]
    assert {r["user_email"] for r in admin} > {"view@akoa.dev"}  # admin sees several people
    assert {r["user_email"] for r in viewer} == {"view@akoa.dev"}  # a viewer only ever sees themselves
    assert len(admin) > len(viewer)


async def test_without_a_token_the_backend_says_no_and_the_agent_sees_it(http_mcp):
    r = await _call(http_mcp, None, "list_services")
    assert r.isError and "401" in r.content[0].text


async def test_a_viewer_can_read_everything_t0(http_mcp, tokens):
    for name in ("list_services", "get_recommendations", "get_costs", "get_scaling_actions", "get_execution_info"):
        r = await _call(http_mcp, tokens["view"], name)
        assert not r.isError, (name, r.content[0].text)
