"""End-to-end: Prometheus (fake) -> measurements -> policy -> HTTP, using the same cluster shape as test_api."""
import pytest
from fastapi.testclient import TestClient

from app import policy_config
from app import recommendations as rec
from app.config import load_settings
from app.main import create_app
from tests.fakes import DownProm, FakeProm

S = load_settings()
CFG = policy_config.load()


def _w(frac, cov, cpu_m, cpu_pct, req=None):
    return dict(frac=frac, cov=cov, cpu_m=cpu_m, cpu_pct=cpu_pct, req=req)


# What the fake cluster "measured" over each window, per service.
SCENARIO = {
    # 2 replicas, 20m average CPU on 200m requested -> scale down; frontend depends on it
    "backend": dict(up=_w(0.0, 1.0, 20, 10), down=_w(0.99, 1.0, 20, 10), idle=_w(0.2, 1.0, None, 10, 12.0)),
    # 1 replica at 150% of request -> scale up
    "frontend": dict(up=_w(0.95, 1.0, 150, 150), down=_w(0.0, 1.0, 150, 150), idle=_w(0.0, 1.0, None, 150, 30.0)),
    # idle forever, nobody depends on it -> scale to zero (high risk)
    "db-service": dict(up=_w(0.0, 1.0, 2, 2), down=_w(1.0, 1.0, 2, 2), idle=_w(1.0, 1.0, None, 2, 0.0)),
}
CAPACITY = {"alloc_cpu": 4.0, "alloc_mem": 8 * 1024**3, "req_cpu": 1.0, "req_mem": 2 * 1024**3}


class RecProm(FakeProm):
    def __init__(self, scenario=SCENARIO, capacity=CAPACITY, cov_override=None):
        super().__init__()
        self.canned: dict[str, float] = {}
        for svc, sc in scenario.items():
            qs = rec.measurement_queries(S, CFG, svc)
            for p in ("up", "down", "idle"):
                w = sc[p]
                cov = w["cov"] if cov_override is None else cov_override
                self.canned[qs[f"{p}_frac"]] = w["frac"]
                self.canned[qs[f"{p}_cov"]] = cov
                self.canned[qs[f"{p}_cpu_pct"]] = w["cpu_pct"]
                if w["cpu_m"] is not None:
                    self.canned[qs[f"{p}_cpu_m"]] = w["cpu_m"]
                if w["req"] is not None:
                    self.canned[qs[f"{p}_req"]] = w["req"]
        for k, q in rec.CAPACITY_QUERIES.items():
            if capacity.get(k) is not None:
                self.canned[q] = capacity[k]

    async def query(self, promql):
        if promql in self.canned:
            self.queries.append(promql)
            return [{"metric": {}, "value": [0, str(self.canned[promql])]}]
        if any(promql == q for qs in (rec.CAPACITY_QUERIES,) for q in qs.values()):
            return []
        if "[" in promql and "_over_time((" in promql or "count_over_time" in promql:
            return []  # a measurement we did not canned: no data
        return await super().query(promql)


def client(prom=None):
    return TestClient(create_app(S, prom or RecProm()))


def by_service(body):
    return {r["service"]: r for r in body["recommendations"]}


def test_recommendations_for_the_demo_cluster():
    body = client().get("/api/recommendations").json()
    assert body["policy"] == "default v1" and body["forecast"]["status"] == "unavailable"
    recs = by_service(body)
    assert set(recs) == {"backend", "frontend", "db-service"}

    be = recs["backend"]
    assert (be["type"], be["replicas_current"], be["replicas_recommended"]) == ("scale_down", 2, 1)
    assert be["risk"] == "MEDIUM" and be["execution"] == "approval_required"
    assert be["approval"] == {"required": True, "level": "engineer", "typed_confirmation": None}
    assert be["cost_impact"]["monthly_delta"] < 0 and be["cost_impact"]["currency"] in ("INR", "USD")
    assert be["summary"].startswith("AKOA recommends scaling backend from 2 to 1 replicas")

    fe = recs["frontend"]
    assert (fe["type"], fe["replicas_recommended"]) == ("scale_up", 3)
    assert fe["cost_impact"]["monthly_delta"] > 0
    assert next(c for c in fe["checks"] if c["id"] == "capacity")["status"] == "pass"

    db = recs["db-service"]
    assert (db["type"], db["replicas_recommended"], db["risk"]) == ("scale_to_zero", 0, "HIGH")
    assert db["approval"] == {"required": True, "level": "admin", "typed_confirmation": "SCALE db-service TO 0"}

    assert {o["service"]: o["outcome"] for o in body["outcomes"]} == dict.fromkeys(recs, "recommendation")


def test_no_automatic_execution_anywhere_by_default():
    body = client().get("/api/recommendations").json()
    assert all(r["execution"] != "auto_eligible" for r in body["recommendations"])


def test_filter_by_service_and_allowlist():
    c = client()
    body = c.get("/api/recommendations", params={"service": "backend"}).json()
    assert [r["service"] for r in body["recommendations"]] == ["backend"]
    assert len(body["outcomes"]) == 1
    r = c.get("/api/recommendations", params={"service": "nginx"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "service_not_found"


def test_service_name_is_never_injected_into_promql():
    prom = RecProm()
    r = TestClient(create_app(S, prom)).get("/api/recommendations", params={"service": 'x"}) or vector(1) #'})
    assert r.status_code == 404
    assert not any("vector(1) #" in q for q in prom.queries)


def test_get_one_recommendation_by_id():
    c = client()
    rid = by_service(c.get("/api/recommendations").json())["db-service"]["id"]
    r = c.get(f"/api/recommendations/{rid}")
    assert r.status_code == 200 and r.json()["type"] == "scale_to_zero"
    assert c.get("/api/recommendations/rec-0000000000").status_code == 404
    bad = c.get("/api/recommendations/not-an-id")
    assert bad.status_code == 404 and bad.json()["error"]["code"] == "recommendation_not_found"


def test_young_service_explains_insufficient_data():
    body = client(RecProm(cov_override=0.1)).get("/api/recommendations").json()
    assert body["recommendations"] == []
    outs = {o["service"]: o for o in body["outcomes"]}
    assert all(o["outcome"] == "insufficient_data" for o in outs.values())
    assert "has data" in outs["backend"]["reason"]


def test_no_data_at_all_is_insufficient_not_a_crash():
    body = client(RecProm(scenario={}, capacity={})).get("/api/recommendations").json()
    assert body["recommendations"] == []
    assert all(o["outcome"] == "insufficient_data" for o in body["outcomes"])


def test_unknown_capacity_downgrades_to_human_check_not_a_guess():
    body = client(RecProm(capacity={})).get("/api/recommendations").json()
    fe = by_service(body)["frontend"]
    assert next(c for c in fe["checks"] if c["id"] == "capacity")["status"] == "unknown"
    assert fe["execution"] == "approval_required"


def test_policy_endpoint_echoes_the_rules():
    p = client().get("/api/policy").json()
    assert p["replicas"]["min_auto"] == 1 and p["safety"]["auto_execute_low_risk"] is False
    assert p["thresholds"]["sustained_fraction"]["scale_down"] == 0.9


def test_prometheus_down_returns_503_like_other_endpoints():
    r = client(DownProm()).get("/api/recommendations")
    assert r.status_code == 503 and r.json()["error"]["code"] == "telemetry_unavailable"


def test_queries_are_sustained_windows_not_instants():
    qs = rec.measurement_queries(S, CFG, "backend")
    assert "[360m:1m]" in qs["down_frac"] and "[30m:1m]" in qs["up_frac"]
    assert "bool 30" in qs["down_frac"] and ">= bool 100" in qs["up_frac"]
    assert 'job="backend"' in qs["idle_req"] and 'handler!="/metrics"' in qs["idle_req"]
