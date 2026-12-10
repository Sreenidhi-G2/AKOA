"""Policy engine rules, tested as pure functions (no Prometheus, no HTTP)."""
import dataclasses

import pytest

from app import policy_config
from app.policy import Capacity, Measurements, ServiceInput, Window, decide
from app.policy_config import PolicyConfigError

NOW = "2026-11-13T00:00:00+00:00"
CFG = policy_config.load()
ROOMY = Capacity(alloc_cpu_m=4000, alloc_mem_mib=8192, free_cpu_m=3000, free_mem_mib=6000)


def cost_fn(svc, n):
    return None


def svc(name="backend", desired=2, status="Healthy", downstream=(), scraped=True, per_cpu=100.0, **w):
    m = Measurements(up=w.get("up", Window()), down=w.get("down", Window()), idle=w.get("idle", Window()))
    return ServiceInput(name, status, desired, per_cpu, 128.0, scraped, tuple(downstream), m)


LOW = Window(frac=0.97, coverage=1.0, cpu_m=20, cpu_pct=10)
HIGH = Window(frac=0.9, coverage=1.0, cpu_m=150, cpu_pct=150)
IDLE = Window(frac=0.99, coverage=1.0, cpu_m=1, cpu_pct=0.5, req=0.0)
CALM = Window(frac=0.0, coverage=1.0, cpu_m=60, cpu_pct=60)


def run(inp, cap=ROOMY, cfg=CFG):
    return decide(cfg, inp, cap, cost_fn, NOW)


# ---------------------------------------------------------------- scale down
def test_scale_down_never_below_floor_even_if_load_is_zero():
    d = run(svc(desired=5, down=Window(frac=1.0, coverage=1.0, cpu_m=0.0, cpu_pct=0)))
    assert d.recommendation.replicas_recommended == 1  # floor, never 0
    assert d.recommendation.type == "scale_down"


def test_scale_down_with_dependents_is_medium_and_needs_engineer():
    r = run(svc(desired=2, downstream=["frontend"], down=LOW)).recommendation
    assert (r.replicas_current, r.replicas_recommended) == (2, 1)
    assert r.risk == "MEDIUM" and any("frontend" in x for x in r.risk_reasons)
    assert r.execution == "approval_required" and r.approval.level == "engineer"
    assert r.approval.typed_confirmation is None


def test_scale_down_plain_is_low_but_still_human_by_default():
    r = run(svc(desired=2, down=Window(frac=0.97, coverage=1.0, cpu_m=70, cpu_pct=35))).recommendation
    assert r is None or r.risk == "LOW"  # 70m on 100m/replica sizes to 2 -> no change
    r = run(svc(desired=3, down=Window(frac=0.97, coverage=1.0, cpu_m=70, cpu_pct=23))).recommendation
    assert r.replicas_recommended == 2 and r.risk == "LOW"
    assert r.execution == "approval_required"  # auto_execute_low_risk is false; forecast unknown


def test_scale_down_removing_most_replicas_is_medium():
    r = run(svc(desired=4, down=LOW)).recommendation
    assert r.replicas_recommended == 1 and r.risk == "MEDIUM"


def test_scale_down_blocked_when_service_unhealthy():
    r = run(svc(desired=2, status="Degraded", down=LOW)).recommendation
    assert r.execution == "blocked" and r.approval.required is False
    assert [c.id for c in r.checks if c.status == "fail"] == ["service_stable"]


def test_scale_down_not_offered_without_enough_history_or_sustain():
    d = run(svc(desired=2, down=Window(frac=0.97, coverage=0.4, cpu_m=20, cpu_pct=10)))
    assert d.recommendation is None and d.outcome.outcome == "insufficient_data"
    d = run(svc(desired=2, up=CALM, down=Window(frac=0.5, coverage=1.0, cpu_m=20, cpu_pct=10)))
    assert d.recommendation is None and d.outcome.outcome == "no_action"


def test_already_right_sized_is_explained():
    d = run(svc(desired=2, up=CALM, down=Window(frac=0.95, coverage=1.0, cpu_m=110, cpu_pct=29)))
    assert d.recommendation is None and d.outcome.outcome == "no_action"
    assert "smallest size" in d.outcome.reason


# ---------------------------------------------------------------- scale up
def test_scale_up_is_capped_per_step_and_medium():
    r = run(svc("frontend", desired=1, status="Warning", up=HIGH)).recommendation
    assert r.type == "scale_up" and r.replicas_recommended == 3  # sized 3, step cap 2 -> 3
    big = Window(frac=0.9, coverage=1.0, cpu_m=1000, cpu_pct=300)
    r = run(svc("frontend", desired=1, up=big)).recommendation
    assert r.replicas_recommended == 3 and any("one step adds at most" in x for x in r.risk_reasons)
    assert r.risk == "MEDIUM" and r.execution == "approval_required"


def test_scale_up_respects_policy_max():
    assert run(svc(desired=10, up=HIGH)).recommendation is None
    r = run(svc(desired=9, up=Window(frac=1.0, coverage=1.0, cpu_m=5000, cpu_pct=500))).recommendation
    assert r.replicas_recommended == 10


def test_scale_up_blocked_when_cluster_has_no_room():
    full = Capacity(alloc_cpu_m=4000, alloc_mem_mib=8192, free_cpu_m=300, free_mem_mib=6000)
    r = run(svc("frontend", desired=1, up=HIGH), cap=full).recommendation
    assert r.execution == "blocked"
    assert next(c for c in r.checks if c.id == "capacity").status == "fail"


def test_scale_up_capacity_unknown_needs_human_not_block():
    r = run(svc("frontend", desired=1, up=HIGH), cap=Capacity()).recommendation
    assert next(c for c in r.checks if c.id == "capacity").status == "unknown"
    assert r.execution == "approval_required"


def test_pressure_wins_over_idle_and_down():
    both = svc(desired=2, up=HIGH, down=LOW, idle=IDLE)
    assert run(both).recommendation.type == "scale_up"


# ---------------------------------------------------------------- scale to zero
def test_scale_to_zero_is_high_risk_admin_typed_confirmation():
    r = run(svc("db-service", desired=1, up=CALM, idle=IDLE)).recommendation
    assert r.type == "scale_to_zero" and r.replicas_recommended == 0
    assert r.risk == "HIGH" and r.execution == "approval_required"
    assert r.approval.required and r.approval.level == "admin"
    assert r.approval.typed_confirmation == "SCALE db-service TO 0"


def test_scale_to_zero_blocked_if_something_depends_on_it():
    r = run(svc("backend", desired=1, up=CALM, idle=IDLE, downstream=["frontend"])).recommendation
    assert r.execution == "blocked" and r.approval.level == "none"
    assert next(c for c in r.checks if c.id == "no_dependents").status == "fail"


def test_scale_to_zero_needs_scraped_metrics_and_real_idle():
    d = run(svc("x", desired=1, up=CALM, idle=IDLE, scraped=False))
    assert d.recommendation is None and d.outcome.outcome == "insufficient_data"
    busy = Window(frac=0.3, coverage=1.0, cpu_m=1, cpu_pct=1, req=5.0)
    assert run(svc("x", desired=1, up=CALM, idle=busy)).recommendation is None


def test_scale_to_zero_never_offered_for_critical_or_when_disabled():
    crit = dataclasses.replace(CFG, critical_services=("db-service",))
    d = run(svc("db-service", desired=1, up=CALM, idle=IDLE), cfg=crit)
    assert d.recommendation is None and "critical" in d.outcome.reason
    off = dataclasses.replace(CFG, allow_scale_to_zero=False)
    assert run(svc("db-service", desired=1, up=CALM, idle=IDLE), cfg=off).recommendation is None


def test_idle_service_with_many_replicas_is_scaled_to_floor_not_zero():
    d = run(svc("db-service", desired=3, up=CALM, down=LOW, idle=IDLE))
    assert d.recommendation.type == "scale_down" and d.recommendation.replicas_recommended == 1


def test_no_recommendation_ever_goes_below_one_except_zero_type():
    for desired in (1, 2, 3, 7):
        for w in (LOW, IDLE, Window(frac=1.0, coverage=1.0, cpu_m=0.0, cpu_pct=0.0, req=0.0)):
            r = run(svc(desired=desired, up=CALM, down=w, idle=w)).recommendation
            if r and r.type != "scale_to_zero":
                assert r.replicas_recommended >= 1


# ---------------------------------------------------------------- auto path & confidence
def test_nothing_is_auto_eligible_without_a_forecast_even_if_enabled():
    cfg = dataclasses.replace(CFG, auto_execute_low_risk=True)
    r = run(svc(desired=3, down=Window(frac=0.97, coverage=1.0, cpu_m=70, cpu_pct=23)), cfg=cfg).recommendation
    assert r.risk == "LOW" and r.execution == "approval_required"  # forecast check is 'unknown'


def test_auto_eligible_only_when_every_gate_is_open():
    cfg = dataclasses.replace(CFG, auto_execute_low_risk=True, forecast_required_for_auto=False)
    r = run(svc(desired=3, down=Window(frac=0.97, coverage=1.0, cpu_m=70, cpu_pct=23)), cfg=cfg).recommendation
    assert r.execution == "auto_eligible" and r.approval.required is False
    # ...but never for MEDIUM or HIGH
    assert run(svc(desired=2, downstream=["f"], down=LOW), cfg=cfg).recommendation.execution == "approval_required"
    assert run(svc("db", desired=1, up=CALM, idle=IDLE), cfg=cfg).recommendation.execution == "approval_required"


def test_confidence_is_measured_and_capped_without_forecast():
    r = run(svc(desired=2, down=Window(frac=0.92, coverage=0.92, cpu_m=20, cpu_pct=10))).recommendation
    assert r.confidence == pytest.approx(0.92 * 0.92, abs=0.01) and "Capped" not in r.confidence_basis
    r = run(svc(desired=2, down=Window(frac=1.0, coverage=1.0, cpu_m=20, cpu_pct=10))).recommendation
    assert r.confidence == 0.85 and "Capped" in r.confidence_basis


def test_id_is_stable_and_changes_with_the_action():
    a = run(svc(desired=2, down=LOW)).recommendation.id
    assert a == run(svc(desired=2, down=LOW)).recommendation.id
    assert a != run(svc(desired=3, down=LOW)).recommendation.id
    assert a.startswith("rec-") and len(a) == 14


def test_unknown_inputs_are_explained_not_guessed():
    assert run(svc(desired=None)).outcome.outcome == "insufficient_data"
    assert run(svc(desired=0)).outcome.reason == "Already scaled to zero."
    d = run(svc(desired=2))  # no measurements at all
    assert d.recommendation is None and d.outcome.outcome == "insufficient_data"


# ---------------------------------------------------------------- config validation
def test_default_policy_file_loads_with_safe_defaults():
    assert CFG.min_replicas_auto == 1 and CFG.auto_execute_low_risk is False
    assert CFG.public()["replicas"]["allow_scale_to_zero"] is True


@pytest.mark.parametrize(
    "path,value",
    [
        (("replicas", "min_auto"), 0),  # automatic floor below 1 is forbidden
        (("lookback", "idle"), "2 hours"),
        (("lookback", "scale_up"), "1m"),
        (("min_coverage"), 0),
        (("thresholds", "low_cpu_pct"), 80),  # low >= target would make it flap
        (("thresholds", "idle_cpu_pct"), 50),
        (("safety", "auto_execute_low_risk"), "yes"),
        (("replicas", "max"), 0),
    ],
)
def test_bad_policy_is_rejected(path, value):
    import yaml

    raw = yaml.safe_load(policy_config.default_path().read_text())
    if isinstance(path, str):
        raw[path] = value
    else:
        raw[path[0]][path[1]] = value
    with pytest.raises(PolicyConfigError):
        policy_config.parse(raw)


def test_missing_policy_file_fails_fast(tmp_path):
    with pytest.raises(PolicyConfigError):
        policy_config.load(tmp_path / "nope.yaml")
