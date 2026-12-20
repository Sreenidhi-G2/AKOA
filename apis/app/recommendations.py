"""Collects the sustained-condition measurements the policy needs, then runs it for each service.

Each rule asks Prometheus one question per window using subqueries at 1-minute resolution, e.g.
"what share of the last 6h was CPU below 30% of request?", so a short spike or dip can't trigger
anything. Service names reach PromQL only after the allowlist check in the routes.
"""
import asyncio

from . import cost as cost_engine
from . import dependencies as deps_cfg
from . import queries, telemetry
from .config import Settings
from .errors import ApiError
from .policy import Capacity, Decision, Measurements, ServiceInput, Window, decide
from .policy_config import PolicyConfig
from .policy_schemas import CostImpact, RecommendationsResponse
from .pricing import Pricing, Profile
from .prometheus import PrometheusClient, scalar
from .telemetry import Fleet

STEP = "1m"
MAX_CONCURRENT_QUERIES = 8  # never flood Prometheus (or the HTTP connection pool) with the ~140 window queries at once


# ------------------------------------------------------------------ queries
def _cpu_pct(s: Settings, svc: str) -> str:
    ns, w, pods = f'namespace="{s.namespace}"', s.rate_window, f'pod=~"{queries.pod_regex(svc)}"'
    usage = f'sum(rate(container_cpu_usage_seconds_total{{{ns},{pods},container!=""}}[{w}]))'
    req = f'sum(kube_pod_container_resource_requests{{{ns},{pods},resource="cpu"}})'
    return f"(100 * {usage} / {req})"


def _cpu_m(s: Settings, svc: str) -> str:
    ns, w, pods = f'namespace="{s.namespace}"', s.rate_window, f'pod=~"{queries.pod_regex(svc)}"'
    return f'(sum(rate(container_cpu_usage_seconds_total{{{ns},{pods},container!=""}}[{w}]))*1000)'


def _req(s: Settings, svc: str) -> str:
    # `or vector(0)`: an instrumented service that never got a request has no series, which is idle, not unknown.
    # Whether the service is scraped at all is checked separately (metrics_scraped).
    return f'(sum(rate(http_requests_total{{namespace="{s.namespace}",job="{svc}",handler!="/metrics"}}[{s.rate_window}])) or vector(0))'


def measurement_queries(s: Settings, cfg: PolicyConfig, svc: str) -> dict[str, str]:
    cpu = _cpu_pct(s, svc)
    sub = lambda n: f"[{n}m:{STEP}]"  # noqa: E731
    up, down, idle = cfg.lookback_up_min, cfg.lookback_down_min, cfg.lookback_idle_min
    return {
        "up_frac": f"avg_over_time(({cpu} >= bool {cfg.pressure_cpu_pct:g}){sub(up)})",
        "up_cov": f"count_over_time({cpu}{sub(up)})/{up}",
        "up_cpu_m": f"avg_over_time({_cpu_m(s, svc)}{sub(up)})",
        "up_cpu_pct": f"avg_over_time({cpu}{sub(up)})",
        "down_frac": f"avg_over_time(({cpu} < bool {cfg.low_cpu_pct:g}){sub(down)})",
        "down_cov": f"count_over_time({cpu}{sub(down)})/{down}",
        "down_cpu_m": f"avg_over_time({_cpu_m(s, svc)}{sub(down)})",
        "down_cpu_pct": f"avg_over_time({cpu}{sub(down)})",
        "idle_frac": f"avg_over_time((({cpu} < bool {cfg.idle_cpu_pct:g}) * ({_req(s, svc)} < bool {cfg.idle_req_rate:g})){sub(idle)})",
        "idle_cov": f"count_over_time({cpu}{sub(idle)})/{idle}",
        "idle_req": f"avg_over_time({_req(s, svc)}{sub(idle)})",
        "idle_cpu_pct": f"avg_over_time({cpu}{sub(idle)})",
    }


CAPACITY_QUERIES = {
    "alloc_cpu": 'sum(kube_node_status_allocatable{resource="cpu"})',
    "alloc_mem": 'sum(kube_node_status_allocatable{resource="memory"})',
    "req_cpu": 'sum(kube_pod_container_resource_requests{resource="cpu"})',
    "req_mem": 'sum(kube_pod_container_resource_requests{resource="memory"})',
}


# ------------------------------------------------------------------ collection
def _window(r: dict[str, float | None], p: str) -> Window:
    return Window(
        frac=r[f"{p}_frac"], coverage=r[f"{p}_cov"], cpu_pct=r[f"{p}_cpu_pct"],
        cpu_m=r.get(f"{p}_cpu_m"), req=r.get(f"{p}_req"),
    )


async def collect_measurements(prom: PrometheusClient, s: Settings, cfg: PolicyConfig, svcs: list[str]):
    """Returns ({service: Measurements}, Capacity). Raises PrometheusUnavailable like every other endpoint."""
    per_svc = {svc: measurement_queries(s, cfg, svc) for svc in svcs}
    jobs = [(svc, k, q) for svc, qs in per_svc.items() for k, q in qs.items()]
    jobs += [(None, k, q) for k, q in CAPACITY_QUERIES.items()]
    gate = asyncio.Semaphore(MAX_CONCURRENT_QUERIES)

    async def ask(q: str):
        async with gate:
            return await prom.query(q)

    results = await asyncio.gather(*(ask(q) for _, _, q in jobs))

    raw: dict[str | None, dict[str, float | None]] = {}
    for (svc, k, _), res in zip(jobs, results):
        raw.setdefault(svc, {})[k] = scalar(res)

    meas = {svc: Measurements(up=_window(raw[svc], "up"), down=_window(raw[svc], "down"), idle=_window(raw[svc], "idle")) for svc in svcs}
    c = raw[None]
    cap = Capacity(
        alloc_cpu_m=None if c["alloc_cpu"] is None else c["alloc_cpu"] * 1000,
        alloc_mem_mib=None if c["alloc_mem"] is None else c["alloc_mem"] / 1024 / 1024,
        free_cpu_m=None if None in (c["alloc_cpu"], c["req_cpu"]) else (c["alloc_cpu"] - c["req_cpu"]) * 1000,
        free_mem_mib=None if None in (c["alloc_mem"], c["req_mem"]) else (c["alloc_mem"] - c["req_mem"]) / 1024 / 1024,
    )
    return meas, cap


# ------------------------------------------------------------------ evaluation
def evaluate(
    s: Settings, cfg: PolicyConfig, fleet: Fleet, meas: dict[str, Measurements], cap: Capacity,
    pricing: Pricing, profile: Profile, svcs: list[str], now: str,
) -> RecommendationsResponse:
    deps = deps_cfg.load(s)

    def cost_fn(svc: str, replicas: int) -> CostImpact | None:
        try:
            e = cost_engine.estimate_replicas(fleet, svc, replicas, pricing, profile)
        except ApiError:
            return None
        return CostImpact(
            currency=pricing.currency, profile=profile.name,  # type: ignore[arg-type]
            monthly_current=e.monthly_current, monthly_new=e.monthly_new,
            monthly_delta=e.monthly_delta, pct_change=e.pct_change,
        )

    decisions: list[Decision] = []
    for svc in svcs:
        summary = fleet.services[svc]
        pr = cost_engine.per_replica(summary, len(fleet.pods.get(svc, [])))
        inp = ServiceInput(
            name=svc,
            status=summary.status,
            desired=summary.replicas_desired,
            per_replica_cpu_m=None if pr is None else pr[0] * 1000,
            per_replica_mem_mib=None if pr is None else pr[1] * 1024,
            metrics_scraped=summary.metrics_scraped,
            downstream=tuple(deps.get(svc, {}).get("downstream", [])),
            measurements=meas[svc],
        )
        decisions.append(decide(cfg, inp, cap, cost_fn, now))

    from .policy_schemas import ForecastInfo

    return RecommendationsResponse(
        generated_at=now,
        policy=f"{cfg.name} v{cfg.version}",
        forecast=ForecastInfo(),
        recommendations=[d.recommendation for d in decisions if d.recommendation],
        outcomes=[d.outcome for d in decisions],
    )


async def build(
    prom: PrometheusClient, s: Settings, cfg: PolicyConfig, pricing: Pricing, profile: Profile, svcs: list[str]
) -> RecommendationsResponse:
    (fleet, (meas, cap)) = await asyncio.gather(
        telemetry.collect_fleet(prom, s), collect_measurements(prom, s, cfg, svcs)
    )
    return evaluate(s, cfg, fleet, meas, cap, pricing, profile, svcs, telemetry.now_iso())
