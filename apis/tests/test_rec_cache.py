"""Protecting Prometheus (and the live pages) from the cost of computing recommendations."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app import policy_config
from app import recommendations as rec
from app.config import load_settings
from app.main import create_app
from app.rec_cache import SingleFlightCache, ttl_from_env
from tests.test_recommendations_api import RecProm


def test_concurrent_identical_requests_share_one_computation():
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "result"

    async def run():
        c = SingleFlightCache(ttl_s=0)  # even with reuse off, simultaneous callers coalesce
        return await asyncio.gather(*(c.get("k", factory) for _ in range(20)))

    assert asyncio.run(run()) == ["result"] * 20 and calls == 1


def test_result_is_reused_until_the_ttl_then_recomputed():
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        return calls

    async def run():
        c = SingleFlightCache(ttl_s=0.1)
        a, b = await c.get("k", factory), await c.get("k", factory)
        await asyncio.sleep(0.15)
        return a, b, await c.get("k", factory)

    assert asyncio.run(run()) == (1, 1, 2)


def test_errors_are_never_cached_and_reach_every_waiter():
    state = {"fail": True, "calls": 0}

    async def factory():
        state["calls"] += 1
        await asyncio.sleep(0.02)
        if state["fail"]:
            raise RuntimeError("prometheus down")
        return "ok"

    async def run():
        c = SingleFlightCache(ttl_s=60)
        rs = await asyncio.gather(*(c.get("k", factory) for _ in range(3)), return_exceptions=True)
        state["fail"] = False
        return rs, await c.get("k", factory)

    rs, after = asyncio.run(run())
    assert all(isinstance(r, RuntimeError) for r in rs) and after == "ok" and state["calls"] == 2


def test_different_keys_are_independent():
    async def run():
        c = SingleFlightCache(ttl_s=60)

        async def f(v):
            return v

        return await c.get("a", lambda: f(1)), await c.get("b", lambda: f(2))

    assert asyncio.run(run()) == (1, 2)


def test_ttl_setting_is_validated_with_a_safe_fallback():
    assert ttl_from_env({}) == 15 and ttl_from_env({"AKOA_RECOMMENDATIONS_TTL_S": "0"}) == 0
    assert ttl_from_env({"AKOA_RECOMMENDATIONS_TTL_S": "30"}) == 30
    for bad in ("abc", "-5", "9999"):
        assert ttl_from_env({"AKOA_RECOMMENDATIONS_TTL_S": bad}) == 15


def test_the_endpoint_does_not_repeat_the_prometheus_work_within_the_ttl():
    prom = RecProm()
    c = TestClient(create_app(load_settings(), prom))
    first = c.get("/api/recommendations").json()
    n = len(prom.queries)
    second = c.get("/api/recommendations").json()
    assert second == first and len(prom.queries) == n  # served from the cache, zero new queries
    c.get("/api/recommendations", params={"service": "backend"})  # a different key is computed fresh
    assert len(prom.queries) > n


def test_prometheus_never_sees_more_than_the_allowed_concurrent_queries():
    prom = RecProm()
    state = {"now": 0, "peak": 0}
    inner = prom.query

    async def slow(promql):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.005)
        try:
            return await inner(promql)
        finally:
            state["now"] -= 1

    prom.query = slow
    s, cfg = load_settings(), policy_config.load()
    asyncio.run(rec.collect_measurements(prom, s, cfg, list(s.services)))
    assert 1 < state["peak"] <= rec.MAX_CONCURRENT_QUERIES
