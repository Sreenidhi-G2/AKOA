"""Approve / reject / execute: roles, typed confirmation, stale detection, cooldown, dry-run vs live,
verification, audit trail, and the hard safety rules. Kubernetes is replaced by FakeScaler; MongoDB by
mongomock-motor; Prometheus by the same canned scenario used for the recommendation tests."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app import passwords
from app.accounts_config import AccountsConfig
from app.config import load_settings
from app.errors import ApiError
from app.execution_config import ExecutionConfig, ExecutionConfigError, load_execution_config
from app.main import create_app
from app.pipeline import check_safe_change
from app.policy_config import load as load_policy
from app.policy_schemas import Recommendation
from app.scaler import KubernetesScaler, ScaleError, build_scaler
from tests.test_recommendations_api import RecProm

ADMIN, ADMIN_PW = "admin@akoa.dev", "correct-horse-battery"
PW = "another-long-pass"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**4)


class FakeScaler:
    def __init__(self, replicas=None, settle=True, fail=None):
        self.replicas = replicas or {"backend": 2, "frontend": 1, "db-service": 1}
        self.settle, self.fail, self.calls = settle, fail, []

    async def current_replicas(self, name):
        return self.replicas[name]

    async def scale(self, name, n):
        if self.fail:
            raise ScaleError(self.fail)
        self.calls.append((name, n))
        if self.settle:
            self.replicas[name] = n

    async def is_settled(self, name, n):
        return self.settle and self.replicas[name] == n


def accounts() -> AccountsConfig:
    return AccountsConfig(mongo_url="mongodb://unused", mongo_db="t", jwt_secret="x" * 40, jwt_ttl_min=60,
                          admin_email=ADMIN, admin_password=ADMIN_PW, require_auth=False, secret_generated=False)


def make(mode="dry_run", scaler=None, prom=None, cooldown=0, verify=0.3):
    ex = ExecutionConfig(mode=mode, verify_timeout_s=verify, verify_poll_s=0.01, cooldown_min=cooldown)
    app = create_app(load_settings(), prom or RecProm(), accounts=accounts(), db=AsyncMongoMockClient()["t"],
                     execution=ex, scaler=scaler)
    return TestClient(app)


def login(c, email=ADMIN, pw=ADMIN_PW):
    r = c.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def team(c):
    admin = login(c)
    for email, role in (("eng@akoa.dev", "engineer"), ("view@akoa.dev", "viewer")):
        r = c.post("/api/users", headers=admin, json={"email": email, "name": role.title(), "role": role, "password": PW})
        assert r.status_code == 201, r.text
    return {"admin": admin, "eng": login(c, "eng@akoa.dev", PW), "view": login(c, "view@akoa.dev", PW)}


def recs(c):
    return {r["service"]: r for r in c.get("/api/recommendations").json()["recommendations"]}


def approve(c, who, rec, **body):
    return c.post(f"/api/recommendations/{rec['id']}/approve", headers=who, json=body)


@pytest.fixture
def dry():
    with make() as c:
        yield c, team(c)


# ------------------------------------------------------------------ access
def test_login_and_role_are_required(dry):
    c, t = dry
    rid = recs(c)["backend"]["id"]
    assert c.post(f"/api/recommendations/{rid}/approve").status_code == 401
    assert c.post(f"/api/recommendations/{rid}/approve", headers=t["view"]).status_code == 403
    assert c.post(f"/api/recommendations/{rid}/reject", headers=t["view"], json={"reason": "no"}).status_code == 403
    assert c.get("/api/scaling-actions").status_code == 401


# ------------------------------------------------------------------ dry run (the default)
def test_dry_run_records_everything_and_touches_nothing():
    scaler = FakeScaler()
    with make(scaler=scaler) as c:
        t = team(c)
        r = approve(c, t["eng"], recs(c)["backend"], note="looks right")
        assert r.status_code == 200, r.text
        a = r.json()
        assert a["status"] == "dry_run" and a["mode"] == "dry_run" and a["service"] == "backend"
        assert a["change"] == {"verb": "scale", "resource": "deployment/backend", "field": "spec.replicas", "from": 2, "to": 1}
        assert a["decision"]["outcome"] == "approved" and a["decision"]["by"]["role"] == "engineer"
        assert a["decision"]["note"] == "looks right" and a["policy"] == "default v1" and a["risk"] == "MEDIUM"
        assert [e["status"] for e in a["timeline"]] == ["approved", "dry_run"]
        assert a["evidence"] and a["cost_impact"]["monthly_delta"] < 0
        assert scaler.calls == []  # nothing was sent

        # readable by a viewer, and visible on the Action History page
        got = c.get(f"/api/scaling-actions/{a['id']}", headers=t["view"])
        assert got.status_code == 200 and got.json()["id"] == a["id"]
        hist = c.get("/api/actions", headers=t["admin"], params={"type": "scaling"}).json()["items"]
        assert {h["type"] for h in hist} == {"scaling.approved", "scaling.dry_run"}
        assert all(h["detail"]["action_id"] == a["id"] and h["target"] == "backend" for h in hist)


def test_dry_run_mode_has_no_scaler_at_all():
    assert build_scaler("dry_run", "default") is None
    assert isinstance(build_scaler("live", "default"), KubernetesScaler)
    with make() as c:  # no scaler passed: the app builds none
        assert c.app.state.pipeline.scaler is None


def test_execution_info_for_the_ui_banner(dry):
    c, t = dry
    assert c.get("/api/execution", headers=t["view"]).json() == {"mode": "dry_run", "verify_timeout_s": 0.3, "cooldown_min": 0}


# ------------------------------------------------------------------ high risk
def test_scale_to_zero_needs_admin_and_the_typed_phrase(dry):
    c, t = dry
    rec = recs(c)["db-service"]
    assert rec["risk"] == "HIGH" and rec["approval"]["typed_confirmation"] == "SCALE db-service TO 0"
    assert approve(c, t["eng"], rec, confirmation="SCALE db-service TO 0").status_code == 403  # role first
    no = approve(c, t["admin"], rec)
    assert no.status_code == 422 and no.json()["error"]["code"] == "confirmation_mismatch"
    wrong = approve(c, t["admin"], rec, confirmation="scale db-service to 0")
    assert wrong.status_code == 422
    assert c.get("/api/scaling-actions", headers=t["admin"]).json()["total"] == 0  # refusals leave no record
    ok = approve(c, t["admin"], rec, confirmation="  SCALE db-service TO 0 ")
    assert ok.status_code == 200 and ok.json()["decision"]["typed_confirmation"] is True
    assert ok.json()["change"]["to"] == 0 and ok.json()["type"] == "scale_to_zero"


# ------------------------------------------------------------------ stale / blocked
def test_blocked_by_policy_cannot_be_approved():
    tight = {"alloc_cpu": 4.0, "alloc_mem": 8 * 1024**3, "req_cpu": 3.9, "req_mem": 2 * 1024**3}  # no room to scale up
    with make(prom=RecProm(capacity=tight)) as c:
        t = team(c)
        fe = recs(c)["frontend"]
        assert fe["execution"] == "blocked"
        r = approve(c, t["admin"], fe)
        assert r.status_code == 409 and r.json()["error"]["code"] == "blocked"
        assert "capacity" in r.json()["error"]["message"].lower()
        assert c.get("/api/scaling-actions", headers=t["admin"]).json()["total"] == 0


def test_a_recommendation_that_no_longer_exists_is_refused(dry):
    c, t = dry
    r = c.post("/api/recommendations/rec-0000000000/approve", headers=t["eng"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "recommendation_changed"
    assert c.post("/api/recommendations/not-an-id/approve", headers=t["eng"]).status_code == 404
    gone = c.post("/api/recommendations/rec-0000000000/approve", headers=t["eng"], json={"service": "nginx"})
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "service_not_found"


def test_changed_data_changes_the_id_so_old_approvals_fail():
    with make() as c:
        t = team(c)
        old = recs(c)["backend"]
    calm = {k: v for k, v in __import__("tests.test_recommendations_api", fromlist=["SCENARIO"]).SCENARIO.items() if k != "backend"}
    with make(prom=RecProm(scenario=calm)) as c2:
        t2 = team(c2)
        r = approve(c2, t2["eng"], old)
        assert r.status_code == 409 and r.json()["error"]["code"] == "recommendation_changed"


# ------------------------------------------------------------------ live execution
def test_live_approval_scales_and_verifies():
    scaler = FakeScaler()
    with make("live", scaler) as c:
        t = team(c)
        r = approve(c, t["eng"], recs(c)["backend"])
        assert r.status_code == 200, r.text
        a = r.json()
        assert a["status"] == "verified" and a["mode"] == "live" and isinstance(a["duration_ms"], int)
        assert scaler.calls == [("backend", 1)]
        assert [e["status"] for e in a["timeline"]] == ["approved", "executed", "verified"]
        types = [h["type"] for h in c.get("/api/actions", headers=t["admin"], params={"type": "scaling"}).json()["items"]]
        assert sorted(types) == ["scaling.approved", "scaling.executed", "scaling.verified"]


def test_live_refuses_when_the_deployment_changed_since_the_recommendation():
    scaler = FakeScaler(replicas={"backend": 3, "frontend": 1, "db-service": 1})  # someone scaled it by hand
    with make("live", scaler) as c:
        t = team(c)
        r = approve(c, t["eng"], recs(c)["backend"])
        assert r.status_code == 409 and r.json()["error"]["code"] == "stale_recommendation"
        assert scaler.calls == [] and c.get("/api/scaling-actions", headers=t["admin"]).json()["total"] == 0


def test_live_failure_is_recorded_honestly():
    scaler = FakeScaler(fail="Kubernetes denied the request")
    with make("live", scaler) as c:
        t = team(c)
        a = approve(c, t["eng"], recs(c)["backend"]).json()
        assert a["status"] == "failed" and "denied" in a["error"]
        assert scaler.calls == []
        failures = c.get("/api/actions", headers=t["admin"], params={"outcome": "failure"}).json()["items"]
        assert [f["type"] for f in failures] == ["scaling.failed"]
        # a failed attempt never reached the cluster, so it does not start a cooldown
        assert c.app.state.pipeline.scaling and a["status"] == "failed"


def test_live_unverified_when_the_deployment_never_settles():
    scaler = FakeScaler(settle=False)
    with make("live", scaler, verify=0.05) as c:
        t = team(c)
        a = approve(c, t["eng"], recs(c)["backend"]).json()
        assert a["status"] == "unverified" and "WAS applied" in a["error"]
        assert scaler.calls == [("backend", 1)]


def test_cooldown_blocks_a_second_change_to_the_same_service():
    scaler = FakeScaler()
    with make("live", scaler, cooldown=10) as c:
        t = team(c)
        rec = recs(c)["backend"]
        assert approve(c, t["eng"], rec).json()["status"] == "verified"
        again = approve(c, t["eng"], rec)
        assert again.status_code == 409 and again.json()["error"]["code"] == "cooldown"
        assert len(scaler.calls) == 1
        other = approve(c, t["eng"], recs(c)["frontend"])  # a different service is unaffected
        assert other.status_code == 200


def test_a_failed_attempt_does_not_start_a_cooldown():
    scaler = FakeScaler(fail="boom")
    with make("live", scaler, cooldown=10) as c:
        t = team(c)
        rec = recs(c)["backend"]
        assert approve(c, t["eng"], rec).json()["status"] == "failed"
        scaler.fail = None
        assert approve(c, t["eng"], rec).json()["status"] == "verified"


def test_only_one_action_per_service_at_a_time():
    class Busy:
        def locked(self):
            return True

    with make() as c:
        t = team(c)
        rec = recs(c)["backend"]
        c.app.state.pipeline.lock_for = lambda service: Busy()
        r = approve(c, t["eng"], rec)
        assert r.status_code == 409 and r.json()["error"]["code"] == "action_in_progress"


# ------------------------------------------------------------------ reject
def test_reject_records_the_reason_and_changes_nothing():
    scaler = FakeScaler()
    with make("live", scaler) as c:
        t = team(c)
        rec = recs(c)["db-service"]
        assert c.post(f"/api/recommendations/{rec['id']}/reject", headers=t["eng"], json={"reason": "x"}).status_code == 422
        r = c.post(f"/api/recommendations/{rec['id']}/reject", headers=t["eng"], json={"reason": "db is used by the nightly job"})
        a = r.json()
        assert r.status_code == 200 and a["status"] == "rejected" and a["decision"]["outcome"] == "rejected"
        assert a["decision"]["note"] == "db is used by the nightly job" and scaler.calls == []
        hist = c.get("/api/actions", headers=t["admin"], params={"type": "scaling.rejected"}).json()["items"]
        assert len(hist) == 1 and hist[0]["outcome"] == "success"


# ------------------------------------------------------------------ reading
def test_list_filters_and_lookups(dry):
    c, t = dry
    approve(c, t["eng"], recs(c)["backend"])
    c.post(f"/api/recommendations/{recs(c)['frontend']['id']}/reject", headers=t["eng"], json={"reason": "not now"})
    body = c.get("/api/scaling-actions", headers=t["view"]).json()
    assert body["total"] == 2 and [i["service"] for i in body["items"]] == ["frontend", "backend"]  # newest first
    assert c.get("/api/scaling-actions", headers=t["view"], params={"status": "rejected"}).json()["total"] == 1
    assert c.get("/api/scaling-actions", headers=t["view"], params={"service": "backend"}).json()["total"] == 1
    page = c.get("/api/scaling-actions", headers=t["view"], params={"limit": 1}).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    nxt = c.get("/api/scaling-actions", headers=t["view"], params={"limit": 1, "cursor": page["next_cursor"]}).json()
    assert nxt["items"][0]["service"] == "backend" and nxt["next_cursor"] is None
    assert c.get("/api/scaling-actions/" + "0" * 32, headers=t["view"]).status_code == 404
    assert c.get("/api/scaling-actions/nope", headers=t["view"]).status_code == 404
    assert c.get("/api/scaling-actions", headers=t["view"], params={"service": "x; drop"}).status_code == 422


# ------------------------------------------------------------------ hard safety rules
def _real(c, t, service="backend") -> Recommendation:
    return Recommendation.model_validate(recs(c)[service])


def test_hard_rules_hold_even_if_the_policy_engine_were_wrong(dry):
    c, t = dry
    pol = load_policy()
    base = _real(c, t, "backend")  # scale_down 2 -> 1
    check_safe_change(base, pol)  # fine as is

    def bad(rec, code="unsafe_change"):
        with pytest.raises(ApiError) as e:
            check_safe_change(rec, pol)
        assert e.value.code == code

    bad(base.model_copy(update={"replicas_recommended": 0}))                        # scale_down must never reach 0
    bad(base.model_copy(update={"replicas_recommended": 2}))                        # not actually a decrease
    bad(base.model_copy(update={"type": "scale_up", "replicas_recommended": 99}))   # above policy max
    bad(base.model_copy(update={"type": "scale_up", "replicas_recommended": 1}))    # scale-up that does not grow
    zero = _real(c, t, "db-service")
    check_safe_change(zero, pol)
    bad(zero.model_copy(update={"risk": "MEDIUM"}))                                 # zero is HIGH or nothing
    bad(zero.model_copy(update={"approval": zero.approval.model_copy(update={"level": "engineer"})}))
    bad(zero.model_copy(update={"approval": zero.approval.model_copy(update={"typed_confirmation": None})}))
    bad(zero.model_copy(update={"replicas_recommended": 1}))


# ------------------------------------------------------------------ configuration
def test_execution_config_defaults_to_the_safe_mode():
    cfg = load_execution_config({})
    assert cfg.mode == "dry_run" and cfg.cooldown_min == 10 and cfg.verify_timeout_s == 60
    assert load_execution_config({"AKOA_EXECUTION_MODE": " LIVE "}).mode == "live"


@pytest.mark.parametrize("env", [
    {"AKOA_EXECUTION_MODE": "yes"}, {"AKOA_EXECUTION_MODE": "true"},
    {"AKOA_VERIFY_TIMEOUT_S": "abc"}, {"AKOA_VERIFY_TIMEOUT_S": "9999"},
    {"AKOA_COOLDOWN_MIN": "-1"}, {"AKOA_VERIFY_POLL_S": "0"},
])
def test_bad_execution_settings_stop_startup(env):
    with pytest.raises(ExecutionConfigError):
        load_execution_config(env)


# ------------------------------------------------------------------ the Kubernetes adapter
class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeApps:
    def __init__(self, replicas=2, ready=2, status_replicas=2):
        self.calls, self.spec, self.ready, self.status_replicas = [], replicas, ready, status_replicas
        self.error = None

    def _maybe_fail(self):
        if self.error:
            raise self.error

    def read_namespaced_deployment_scale(self, name, ns, **kw):
        self.calls.append(("read_scale", name, ns, kw.get("_request_timeout")))
        self._maybe_fail()
        return _Obj(spec=_Obj(replicas=self.spec))

    def patch_namespaced_deployment_scale(self, name, ns, body, **kw):
        self.calls.append(("patch_scale", name, ns, body))
        self._maybe_fail()
        self.spec = body["spec"]["replicas"]

    def read_namespaced_deployment(self, name, ns, **kw):
        self._maybe_fail()
        return _Obj(spec=_Obj(replicas=self.spec), status=_Obj(replicas=self.status_replicas, ready_replicas=self.ready))


class KubeErr(Exception):
    def __init__(self, status, reason="Internal Server Error"):
        self.status, self.reason, self.body = status, reason, "SECRET-RESPONSE-BODY"


def test_kubernetes_scaler_sets_only_the_replica_count():
    api = FakeApps()
    s = KubernetesScaler("default", api=api)
    assert asyncio.run(s.current_replicas("backend")) == 2
    asyncio.run(s.scale("backend", 1))
    assert api.calls[-1] == ("patch_scale", "backend", "default", {"spec": {"replicas": 1}})
    assert api.calls[0][3] == 10  # every call has a timeout


def test_settled_means_spec_status_and_ready_all_match():
    def settled(name, **kw):
        return asyncio.run(KubernetesScaler("default", api=FakeApps(**kw)).is_settled(name, kw["replicas"]))

    assert settled("backend", replicas=1, ready=1, status_replicas=1)
    assert not settled("backend", replicas=1, ready=1, status_replicas=2)  # old pod still terminating
    assert not settled("backend", replicas=1, ready=0, status_replicas=1)  # new pod not ready
    assert settled("db-service", replicas=0, ready=None, status_replicas=None)


@pytest.mark.parametrize("status,text", [(404, "not found"), (403, "denied"), (500, "failed")])
def test_kubernetes_errors_become_short_safe_messages(status, text):
    api = FakeApps()
    api.error = KubeErr(status)
    with pytest.raises(ScaleError) as e:
        asyncio.run(KubernetesScaler("default", api=api).scale("backend", 1))
    assert text in str(e.value) and "SECRET-RESPONSE-BODY" not in str(e.value)
