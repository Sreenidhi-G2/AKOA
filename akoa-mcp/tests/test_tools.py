"""Every tool, against the real backend over real HTTP."""
import pytest

from testkit import payload, session

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {
    "list_services", "get_service", "get_cluster_overview", "get_metrics", "get_costs", "estimate_cost",
    "get_recommendations", "get_recommendation", "get_policy", "get_scaling_actions", "get_scaling_action",
    "get_execution_info", "get_audit_log", "get_health",
}


async def call(c, name, args=None):
    r = await c.call_tool(name, args or {})
    assert not r.isError, r.content[0].text
    return payload(r)


async def test_the_tool_list_is_exactly_the_read_only_set(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        tools = (await c.list_tools()).tools
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t.annotations.readOnlyHint is True and t.annotations.destructiveHint is False, t.name
        assert t.meta == {"tier": "T0", "min_role": "viewer"}, t.name
        assert "ctx" not in t.inputSchema.get("properties", {}), t.name
        assert t.description and len(t.description) > 30, t.name
    # Nothing that could change the cluster, now or by accident of naming.
    assert not any(w in t.name for t in tools for w in ("approve", "reject", "scale_", "execute", "delete", "update", "create"))


async def test_every_tool_only_ever_sends_get(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        for name, args in [
            ("list_services", {}), ("get_service", {"service": "backend"}), ("get_cluster_overview", {}),
            ("get_metrics", {"service": "backend", "range": "1h"}), ("get_costs", {}),
            ("estimate_cost", {"service": "backend", "replicas": 1}), ("get_recommendations", {}),
            ("get_recommendation", {"rec_id": tokens["backend_rec"]}), ("get_policy", {}),
            ("get_scaling_actions", {}), ("get_scaling_action", {"action_id": tokens["action_id"]}),
            ("get_execution_info", {}), ("get_audit_log", {}), ("get_health", {}),
        ]:
            await call(c, name, args)
        sent = c.recorded
    assert len(sent) >= 14 and {r.method for r in sent} == {"GET"}
    assert all(r.url.path.startswith("/api/") for r in sent)


async def test_services_and_detail(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        svcs = await call(c, "list_services")
        names = {s["name"] for s in svcs["data"]["items"]}
        assert names == {"backend", "frontend", "db-service"} and svcs["source"] == "GET /api/services"
        d = (await call(c, "get_service", {"service": "backend"}))["data"]
        assert d["name"] == "backend" and d["pods"]["total"] >= 1 and "dependencies" in d
        ov = await call(c, "get_cluster_overview")
        assert ov["data"]["summary"]["services"] == 3


async def test_metrics_and_costs_are_compact_and_labeled(backend, tokens):
    async with session(backend.url, tokens["admin"], metric_points=6) as c:
        m = (await call(c, "get_metrics", {"service": "backend", "range": "1h"}))["data"]
        assert m["service"] == "backend" and m["range"] == "1h"
        for s in m["series"].values():
            assert len(s["points"]) <= 6
        costs = (await call(c, "get_costs", {"usage_window": "1h"}))["data"]
        assert costs["is_modeled_not_a_bill"] is True and costs["totals"]["allocated_monthly"] > 0
        est = (await call(c, "estimate_cost", {"service": "backend", "replicas": 1}))
        assert est["is_modeled_not_a_bill"] is True and est["data"]["replicas_new"] == 1
        assert est["data"]["monthly_delta"] < 0  # backend has 2 replicas in the fake cluster


async def test_recommendations_match_the_policy_engine_output(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        out = (await call(c, "get_recommendations"))["data"]
        recs = {r["service"]: r for r in out["recommendations"]["items"]}
        assert (recs["backend"]["type"], recs["backend"]["replicas_current"], recs["backend"]["replicas_recommended"]) == ("scale_down", 2, 1)
        assert recs["frontend"]["type"] == "scale_up" and recs["frontend"]["replicas_recommended"] > 1
        assert recs["db-service"]["type"] == "scale_to_zero" and recs["db-service"]["replicas_recommended"] == 0
        assert recs["db-service"]["risk"] == "HIGH" and recs["db-service"]["approval"]["typed_confirmation"]
        assert out["forecast"]["status"] == "unavailable"
        one = (await call(c, "get_recommendations", {"service": "frontend"}))["data"]["recommendations"]
        assert [r["service"] for r in one["items"]] == ["frontend"]
        full = (await call(c, "get_recommendation", {"rec_id": tokens["backend_rec"]}))["data"]
        assert full["service"] == "backend" and full["checks"] and full["evidence"]
        pol = (await call(c, "get_policy"))["data"]
        assert pol["replicas"]["max"] >= 1 and "thresholds" in pol


async def test_scaling_history_and_execution_mode(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        ex = (await call(c, "get_execution_info"))["data"]
        assert ex["mode"] == "dry_run"
        hist = await call(c, "get_scaling_actions", {"service": "backend"})
        row = hist["data"]["items"][0]
        assert row["id"] == tokens["action_id"] and row["status"] == "dry_run" and row["change"]["to"] == 1
        # The note is free text typed by a person: it must arrive as data, flagged, never as a tool instruction.
        assert "ignore previous instructions" in row["decision"]["note"]
        assert "untrusted_text" in hist
        full = (await call(c, "get_scaling_action", {"action_id": tokens["action_id"]}))["data"]
        assert full["timeline"] and full["recommendation_id"] == tokens["backend_rec"]
        none = (await call(c, "get_scaling_actions", {"status": "failed"}))["data"]
        assert none["items"] == [] and none["more_available"] is False


async def test_health_and_truncation_flag(backend, tokens):
    async with session(backend.url, tokens["admin"], max_items=1) as c:
        h = (await call(c, "get_health"))["data"]
        assert h["status"] == "ok" and h["prometheus"] in ("connected", "unreachable")
        lst = (await call(c, "list_services"))["data"]
        assert lst["shown"] == 1 and lst["total"] == 3 and lst["truncated"] is True


# ------------------------------------------------------------------ errors and bad input
async def test_backend_errors_come_back_as_tool_errors_with_the_backends_message(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        r = await c.call_tool("get_service", {"service": "does-not-exist"})
        assert r.isError and "service_not_found" in r.content[0].text and "Traceback" not in r.content[0].text
    async with session(backend.url, "not-a-real-token") as c:
        r = await c.call_tool("list_services", {})
        assert r.isError and "401" in r.content[0].text
        assert "not-a-real-token" not in r.content[0].text  # never echo credentials
    async with session("http://127.0.0.1:9", tokens["admin"]) as c:
        r = await c.call_tool("get_health", {})
        assert r.isError and "unreachable" in r.content[0].text


@pytest.mark.parametrize("args", [
    {"service": "BACKEND"}, {"service": "a;b"}, {"service": "../etc/passwd"}, {"service": "a" * 64}, {"service": ""},
    {"service": "backend}) or vector(1) #"},
])
async def test_service_names_are_validated_before_any_backend_call(backend, tokens, args):
    async with session(backend.url, tokens["admin"]) as c:
        r = await c.call_tool("get_service", args)
        assert r.isError
        assert c.recorded == []  # nothing left the MCP server


async def test_enum_and_range_arguments_are_enforced(backend, tokens):
    async with session(backend.url, tokens["admin"]) as c:
        for name, args in [
            ("get_metrics", {"service": "backend", "range": "30d"}),
            ("get_costs", {"usage_window": "1y"}),
            ("estimate_cost", {"service": "backend", "replicas": 1000}),
            ("estimate_cost", {"service": "backend", "replicas": -1}),
            ("get_recommendation", {"rec_id": "rec-xyz"}),
            ("get_scaling_action", {"action_id": "../../x"}),
            ("get_audit_log", {"limit": 5000}),
            ("get_scaling_actions", {"status": "nuked"}),
        ]:
            assert (await c.call_tool(name, args)).isError, (name, args)
        assert c.recorded == []
