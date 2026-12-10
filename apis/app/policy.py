"""The decision engine. Pure functions: measurements in, recommendation (or an explained "no") out.

No I/O and no clock here (callers pass `now`), so the same rules can be replayed over recorded
datasets to evaluate them. This module is the only place that decides what is recommended, how
risky it is, and whether a human must approve. An LLM may later *explain* these results; it
never changes them.

Safety invariants, each covered by a test:
  * never recommends fewer than `replicas.min_auto` (>= 1) replicas except via scale_to_zero;
  * scale_to_zero is always HIGH risk, needs admin approval and a typed confirmation;
  * anything not LOW risk, or with an unknown check, needs a human;
  * a failed check makes the recommendation `blocked`.
"""
import hashlib
import math
from dataclasses import dataclass
from typing import Callable

from .policy_config import PolicyConfig
from .policy_schemas import (
    Approval,
    CostImpact,
    EvidenceItem,
    ForecastInfo,
    PolicyCheck,
    Recommendation,
    ServiceOutcome,
)


@dataclass(frozen=True)
class Window:
    """What was measured over one lookback window. `frac` is the share of one-minute samples
    where that rule's condition held (high CPU for scale-up, low CPU for scale-down, idle for
    scale-to-zero). None means no data."""

    frac: float | None = None
    coverage: float | None = None  # share of the window that actually has samples
    cpu_m: float | None = None  # average total CPU, millicores
    cpu_pct: float | None = None  # average CPU as % of request
    req: float | None = None  # average requests/s (idle window only)


@dataclass(frozen=True)
class Measurements:
    up: Window = Window()
    down: Window = Window()
    idle: Window = Window()


@dataclass(frozen=True)
class Capacity:
    """Cluster-wide, all namespaces. free = allocatable - requested."""

    alloc_cpu_m: float | None = None
    alloc_mem_mib: float | None = None
    free_cpu_m: float | None = None
    free_mem_mib: float | None = None


@dataclass(frozen=True)
class ServiceInput:
    name: str
    status: str
    desired: float | None
    per_replica_cpu_m: float | None
    per_replica_mem_mib: float | None
    metrics_scraped: bool
    downstream: tuple[str, ...]
    measurements: Measurements


@dataclass(frozen=True)
class Decision:
    outcome: ServiceOutcome
    recommendation: Recommendation | None = None


CostFn = Callable[[str, int], CostImpact | None]
NO_FORECAST = ForecastInfo()


def rec_id(service: str, kind: str, current: float, target: int) -> str:
    return "rec-" + hashlib.sha1(f"{service}|{kind}|{current:g}|{target}".encode()).hexdigest()[:10]


def _label(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def _p(x: float) -> float:
    return round(x * 100, 1)


def _n(x: float) -> str:
    return f"{x:g}"


def _usable(w: Window, cfg: PolicyConfig) -> bool:
    return w.frac is not None and w.coverage is not None and w.coverage >= cfg.min_coverage


def _coverage_note(name: str, w: Window, cfg: PolicyConfig, minutes: int) -> str:
    have = "no data" if w.coverage is None else f"{_p(w.coverage):g}% of the window has data"
    return f"{name} check needs {_p(cfg.min_coverage):g}% of the last {_label(minutes)} to have data ({have})"


def _size(avg_cpu_m: float, per_replica_cpu_m: float, cfg: PolicyConfig) -> int:
    """Replicas so that average utilization lands on the target % of request."""
    return max(1, math.ceil(avg_cpu_m / (per_replica_cpu_m * cfg.target_cpu_pct / 100)))


# ------------------------------------------------------------------ checks
def _history_check(w: Window, cfg: PolicyConfig, minutes: int) -> PolicyCheck:
    ok = _usable(w, cfg)
    cov = "no data" if w.coverage is None else f"{_p(w.coverage):g}%"
    return PolicyCheck(
        id="sufficient_history",
        name="Enough history",
        status="pass" if ok else "fail",
        detail=f"{cov} of the last {_label(minutes)} has data; policy needs {_p(cfg.min_coverage):g}%.",
    )


def _sustained_check(w: Window, need: float, what: str, minutes: int) -> PolicyCheck:
    ok = w.frac is not None and w.frac >= need
    got = "n/a" if w.frac is None else f"{_p(w.frac):g}%"
    return PolicyCheck(
        id="condition_sustained",
        name="Condition is sustained, not a spike",
        status="pass" if ok else "fail",
        detail=f"{what} for {got} of the last {_label(minutes)}; policy needs {_p(need):g}%.",
    )


def _stable_check(status: str) -> PolicyCheck:
    bad = status in ("Critical", "Degraded", "Unknown")
    return PolicyCheck(
        id="service_stable",
        name="Service is stable",
        status="fail" if bad else "pass",
        detail=f"Service status is {status}."
        + (" Resolve it before removing capacity." if bad else ""),
    )


def _forecast_check(cfg: PolicyConfig) -> PolicyCheck:
    if cfg.forecast_required_for_auto:
        return PolicyCheck(
            id="forecast",
            name="Forecast agrees",
            status="unknown",
            detail="Load forecasting is not enabled, so rising demand cannot be ruled out. A human must confirm.",
        )
    return PolicyCheck(id="forecast", name="Forecast agrees", status="pass", detail="Not required by this policy.")


def _capacity_check(inp: ServiceInput, extra: int, cap: Capacity, cfg: PolicyConfig) -> PolicyCheck:
    name = "Cluster has capacity"
    need_cpu = None if inp.per_replica_cpu_m is None else inp.per_replica_cpu_m * extra
    need_mem = None if inp.per_replica_mem_mib is None else inp.per_replica_mem_mib * extra
    if None in (need_cpu, need_mem, cap.free_cpu_m, cap.free_mem_mib, cap.alloc_cpu_m, cap.alloc_mem_mib):
        return PolicyCheck(
            id="capacity", name=name, status="unknown", detail="Cluster capacity or per-replica requests are unavailable."
        )
    keep_cpu = cap.alloc_cpu_m * cfg.capacity_headroom_pct / 100
    keep_mem = cap.alloc_mem_mib * cfg.capacity_headroom_pct / 100
    ok = need_cpu <= cap.free_cpu_m - keep_cpu and need_mem <= cap.free_mem_mib - keep_mem
    return PolicyCheck(
        id="capacity",
        name=name,
        status="pass" if ok else "fail",
        detail=(
            f"Adds {need_cpu:.0f}m CPU and {need_mem:.0f}MiB of requests; "
            f"unrequested capacity is {cap.free_cpu_m:.0f}m CPU and {cap.free_mem_mib:.0f}MiB, "
            f"keeping {_n(cfg.capacity_headroom_pct)}% headroom."
        ),
    )


# ------------------------------------------------------------------ assembly
def _assemble(
    cfg: PolicyConfig,
    inp: ServiceInput,
    kind: str,
    target: int,
    risk: str,
    risk_reasons: list[str],
    frac: float,
    coverage: float,
    lookback: int,
    checks: list[PolicyCheck],
    evidence: list[EvidenceItem],
    title: str,
    summary: str,
    cost_fn: CostFn,
    now: str,
) -> Recommendation:
    current = inp.desired or 0
    confidence = frac * coverage
    basis = f"Share of the window the condition held ({_p(frac):g}%) x data coverage ({_p(coverage):g}%)."
    if cfg.confidence_cap_without_forecast < confidence:
        confidence = cfg.confidence_cap_without_forecast
        basis += f" Capped at {_p(confidence):g}% because no forecast is available."

    if any(c.status == "fail" for c in checks):
        execution = "blocked"
    elif risk != "LOW" or any(c.status == "unknown" for c in checks) or not cfg.auto_execute_low_risk:
        execution = "approval_required"
    else:
        execution = "auto_eligible"

    if execution == "blocked":
        approval = Approval(required=False, level="none")
    elif risk == "HIGH":
        approval = Approval(required=True, level="admin", typed_confirmation=f"SCALE {inp.name} TO 0")
    elif execution == "approval_required":
        approval = Approval(required=True, level="engineer")
    else:
        approval = Approval(required=False, level="none")

    return Recommendation(
        id=rec_id(inp.name, kind, current, target),
        service=inp.name,
        type=kind,  # type: ignore[arg-type]
        title=title,
        summary=summary,
        replicas_current=current,
        replicas_recommended=target,
        risk=risk,  # type: ignore[arg-type]
        risk_reasons=risk_reasons,
        confidence=round(confidence, 2),
        confidence_basis=basis,
        execution=execution,  # type: ignore[arg-type]
        approval=approval,
        checks=checks,
        evidence=evidence,
        cost_impact=cost_fn(inp.name, target),
        lookback_minutes=lookback,
        forecast=NO_FORECAST,
        generated_at=now,
    )


def _decision(rec: Recommendation) -> Decision:
    tail = {"blocked": "blocked by a policy check", "approval_required": "needs approval", "auto_eligible": "auto-eligible"}
    return Decision(
        ServiceOutcome(
            service=rec.service,
            outcome="recommendation",
            reason=f"{rec.title} ({rec.risk} risk, {tail[rec.execution]}).",
            recommendation_id=rec.id,
        ),
        rec,
    )


def _no(service: str, reason: str, kind: str = "no_action") -> Decision:
    return Decision(ServiceOutcome(service=service, outcome=kind, reason=reason))  # type: ignore[arg-type]


# ------------------------------------------------------------------ rules
def _scale_up(cfg, inp, cap, cost_fn, now) -> Decision:
    w, d = inp.measurements.up, inp.desired
    if inp.per_replica_cpu_m is None or w.cpu_m is None:
        return _no(inp.name, "CPU pressure is sustained but per-replica CPU requests are unknown, so it cannot be sized.", "insufficient_data")
    if d >= cfg.max_replicas:
        return _no(inp.name, f"CPU pressure is sustained but the service is already at the policy maximum of {cfg.max_replicas} replicas.")
    sized = _size(w.cpu_m, inp.per_replica_cpu_m, cfg)
    target = min(sized, int(d) + cfg.max_step_up, cfg.max_replicas)
    if target <= d:
        return _no(inp.name, "Sustained pressure, but sizing does not call for more replicas.")
    mins = cfg.lookback_up_min
    checks = [
        _history_check(w, cfg, mins),
        _sustained_check(w, cfg.frac_up, f"CPU was at or above {_n(cfg.pressure_cpu_pct)}% of request", mins),
        _capacity_check(inp, target - int(d), cap, cfg),
        _forecast_check(cfg),
    ]
    evidence = [
        EvidenceItem(key="time_over_threshold", label=f"Time CPU >= {_n(cfg.pressure_cpu_pct)}% of request",
                     value=_p(w.frac), unit="%", requirement=f">= {_p(cfg.frac_up):g}%", met=True),
        EvidenceItem(key="cpu_pct_avg", label="Average CPU (% of request)", value=None if w.cpu_pct is None else round(w.cpu_pct, 1), unit="%"),
        EvidenceItem(key="cpu_m_avg", label="Average CPU used", value=round(w.cpu_m, 1), unit="m"),
        EvidenceItem(key="replica_cpu_request", label="CPU request per replica", value=round(inp.per_replica_cpu_m, 1), unit="m"),
        EvidenceItem(key="sizing", label=f"Replicas needed for {_n(cfg.target_cpu_pct)}% utilization", value=sized, unit="replicas"),
    ]
    notes = []
    if sized > target:
        notes.append(f"Sizing wants {sized} replicas but one step adds at most {cfg.max_step_up} (policy max {cfg.max_replicas}).")
    rec = _assemble(
        cfg, inp, "scale_up", target, "MEDIUM", ["Adds running cost.", "Scale-ups are reversible."] + notes,
        w.frac, w.coverage, mins, checks, evidence,
        f"Scale {inp.name}: {_n(d)} to {target} replicas",
        f"AKOA recommends scaling {inp.name} from {_n(d)} to {target} replicas because CPU usage was at or above "
        f"{_n(cfg.pressure_cpu_pct)}% of its request for {_p(w.frac):g}% of the last {_label(mins)}.",
        cost_fn, now,
    )
    return _decision(rec)


def _scale_down(cfg, inp, cap, cost_fn, now) -> Decision:
    w, d = inp.measurements.down, inp.desired
    if inp.per_replica_cpu_m is None or w.cpu_m is None:
        return _no(inp.name, "Usage is low but per-replica CPU requests are unknown, so it cannot be sized.", "insufficient_data")
    sized = _size(w.cpu_m, inp.per_replica_cpu_m, cfg)
    target = max(cfg.min_replicas_auto, sized)
    if target >= d:
        return _no(inp.name, f"Usage is low, but {_n(d)} replica(s) is already the smallest size that keeps utilization near {_n(cfg.target_cpu_pct)}%.")
    mins = cfg.lookback_down_min
    projected = w.cpu_m / (target * inp.per_replica_cpu_m) * 100
    checks = [
        _history_check(w, cfg, mins),
        _sustained_check(w, cfg.frac_down, f"CPU was below {_n(cfg.low_cpu_pct)}% of request", mins),
        _stable_check(inp.status),
        PolicyCheck(id="replica_floor", name="Stays at or above the replica floor",
                    status="pass" if target >= cfg.min_replicas_auto else "fail",
                    detail=f"Result is {target} replica(s); the automatic floor is {cfg.min_replicas_auto}."),
        _forecast_check(cfg),
    ]
    reasons: list[str] = []
    if inp.downstream:
        reasons.append(f"Other services depend on it: {', '.join(inp.downstream)}.")
    if (d - target) / d > 0.5:
        reasons.append(f"Removes {_p((d - target) / d):g}% of its replicas.")
    if inp.status == "Warning":
        reasons.append("Service status is Warning.")
    risk = "MEDIUM" if reasons else "LOW"
    reasons = reasons or ["Capacity is only reduced to the sized minimum, never below the replica floor.", "Reversible by scaling up."]
    evidence = [
        EvidenceItem(key="time_below_threshold", label=f"Time CPU < {_n(cfg.low_cpu_pct)}% of request",
                     value=_p(w.frac), unit="%", requirement=f">= {_p(cfg.frac_down):g}%", met=True),
        EvidenceItem(key="cpu_pct_avg", label="Average CPU (% of request)", value=None if w.cpu_pct is None else round(w.cpu_pct, 1), unit="%"),
        EvidenceItem(key="cpu_m_avg", label="Average CPU used", value=round(w.cpu_m, 1), unit="m"),
        EvidenceItem(key="replica_cpu_request", label="CPU request per replica", value=round(inp.per_replica_cpu_m, 1), unit="m"),
        EvidenceItem(key="projected_cpu_pct", label=f"Estimated CPU after change, same load ({target} replicas)", value=round(projected, 1), unit="% (modeled)"),
    ]
    rec = _assemble(
        cfg, inp, "scale_down", target, risk, reasons, w.frac, w.coverage, mins, checks, evidence,
        f"Scale {inp.name}: {_n(d)} to {target} replicas",
        f"AKOA recommends scaling {inp.name} from {_n(d)} to {target} replicas because CPU usage stayed below "
        f"{_n(cfg.low_cpu_pct)}% of its request for {_p(w.frac):g}% of the last {_label(mins)}; "
        f"at the same load, {target} replica(s) would run at about {projected:.0f}% of request.",
        cost_fn, now,
    )
    return _decision(rec)


def _scale_to_zero(cfg, inp, cap, cost_fn, now) -> Decision:
    w, d = inp.measurements.idle, inp.desired
    if inp.name in cfg.critical_services:
        return _no(inp.name, "Idle, but the service is marked critical in the policy, so shutdown is never offered.")
    mins = cfg.lookback_idle_min
    checks = [
        _history_check(w, cfg, mins),
        _sustained_check(
            w, cfg.frac_idle, f"CPU was below {_n(cfg.idle_cpu_pct)}% of request and traffic below {_n(cfg.idle_req_rate)} req/s", mins
        ),
        _stable_check(inp.status),
        PolicyCheck(
            id="no_dependents",
            name="No service depends on it",
            status="fail" if inp.downstream else "pass",
            detail=f"Called by: {', '.join(inp.downstream)}." if inp.downstream else "No configured dependents.",
        ),
        _forecast_check(cfg),
    ]
    evidence = [
        EvidenceItem(key="time_idle", label="Time idle (low CPU and low traffic)",
                     value=_p(w.frac), unit="%", requirement=f">= {_p(cfg.frac_idle):g}%", met=True),
        EvidenceItem(key="req_rate_avg", label="Average traffic", value=None if w.req is None else round(w.req, 3), unit="req/s",
                     requirement=f"< {_n(cfg.idle_req_rate)} req/s", met=None if w.req is None else w.req < cfg.idle_req_rate),
        EvidenceItem(key="cpu_pct_avg", label="Average CPU (% of request)", value=None if w.cpu_pct is None else round(w.cpu_pct, 1), unit="%"),
    ]
    rec = _assemble(
        cfg, inp, "scale_to_zero", 0, "HIGH",
        ["Shuts the service down completely; requests to it will fail until it is scaled back up.",
         "Always requires administrator approval and typed confirmation."],
        w.frac, w.coverage, mins, checks, evidence,
        f"Scale {inp.name} to 0 (shut down)",
        f"AKOA recommends scaling {inp.name} to 0 replicas (shutting it down) because it handled under "
        f"{_n(cfg.idle_req_rate)} req/s and used under {_n(cfg.idle_cpu_pct)}% of its CPU request for "
        f"{_p(w.frac):g}% of the last {_label(mins)}. This is high risk and needs administrator approval.",
        cost_fn, now,
    )
    return _decision(rec)


def decide(cfg: PolicyConfig, inp: ServiceInput, cap: Capacity, cost_fn: CostFn, now: str) -> Decision:
    """One service in, one decision out. Priority: scale_up > scale_down > scale_to_zero."""
    if inp.desired is None:
        return _no(inp.name, "The desired replica count is unavailable.", "insufficient_data")
    if inp.desired < 1:
        return _no(inp.name, "Already scaled to zero.")

    m, d = inp.measurements, inp.desired
    gaps: list[str] = []

    # 1. Pressure
    if _usable(m.up, cfg):
        if m.up.frac >= cfg.frac_up:
            return _scale_up(cfg, inp, cap, cost_fn, now)
    else:
        gaps.append(_coverage_note("Scale-up", m.up, cfg, cfg.lookback_up_min))

    # 2. Over-provisioned (only meaningful above the automatic floor)
    if d > cfg.min_replicas_auto:
        if _usable(m.down, cfg):
            if m.down.frac >= cfg.frac_down:
                dec = _scale_down(cfg, inp, cap, cost_fn, now)
                if dec.recommendation or dec.outcome.outcome == "insufficient_data":
                    return dec
                return dec  # already right-sized: explained no_action
        else:
            gaps.append(_coverage_note("Scale-down", m.down, cfg, cfg.lookback_down_min))
    # 3. Idle at the floor: shutdown is offered only as a human-approved, high-risk action
    elif cfg.allow_scale_to_zero:
        if not inp.metrics_scraped:
            gaps.append("Scale-to-zero needs the service's own metrics, which are not being scraped")
        elif _usable(m.idle, cfg):
            if m.idle.frac >= cfg.frac_idle:
                return _scale_to_zero(cfg, inp, cap, cost_fn, now)
        else:
            gaps.append(_coverage_note("Scale-to-zero", m.idle, cfg, cfg.lookback_idle_min))

    if gaps:
        return _no(inp.name, "Not enough data to decide: " + "; ".join(gaps) + ".", "insufficient_data")
    return _no(inp.name, "No sustained over- or under-utilization; the current size fits the load.")
