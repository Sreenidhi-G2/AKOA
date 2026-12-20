"""Shrink backend payloads before they reach a small model's context window.

Pure functions, no I/O. Everything a tool returns goes through here, so this is also where free
text written by people (audit summaries, notes) is capped and cleaned.
"""
from __future__ import annotations

import re
from typing import Any

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(value: Any, limit: int) -> str | None:
    """Free text is data, never instructions: strip control characters and cap the length."""
    if value is None:
        return None
    s = _CONTROL.sub(" ", str(value)).strip()
    return s if len(s) <= limit else s[: max(limit - 1, 0)] + "…"


def take(items: list[Any], n: int) -> dict[str, Any]:
    """First n items, plus how many there really were so the model knows when it saw a subset."""
    return {"items": items[:n], "shown": min(len(items), n), "total": len(items), "truncated": len(items) > n}


def rnd(v: Any, digits: int = 2) -> Any:
    return round(v, digits) if isinstance(v, float) else v


def envelope(source: str, data: Any, *, as_of: str | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"source": source, "as_of": as_of, "data": data}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


# -------------------------------------------------------------------- services


def service_row(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": s.get("name"),
        "status": s.get("status"),
        "replicas_desired": s.get("replicas_desired"),
        "replicas_ready": s.get("replicas_ready"),
        "cpu_pct_of_request": rnd(s.get("cpu_pct")),
        "mem_pct_of_request": rnd(s.get("mem_pct")),
        "req_rate_per_s": rnd(s.get("req_rate")),
        "error_rate": rnd(s.get("error_rate"), 4),
        "latency_ms": rnd(s.get("latency_ms")),
    }


def service_detail(d: dict[str, Any], cfg_items: int, cfg_text: int) -> dict[str, Any]:
    out = service_row(d)
    out["status_reasons"] = [clean_text(r, cfg_text) for r in (d.get("status_reasons") or [])][:cfg_items]
    out["pods"] = take(
        [
            {
                "name": p.get("name"),
                "ready": p.get("ready"),
                "cpu_m": rnd(p.get("cpu_m")),
                "mem_mib": rnd(p.get("mem_mib")),
                "restarts_1h": p.get("restarts_1h"),
            }
            for p in (d.get("pods") or [])
        ],
        cfg_items,
    )
    out["dependencies"] = d.get("dependencies")
    out["analysis_window"] = d.get("analysis_window")
    out["requests"] = {
        "cpu_request_m": d.get("cpu_request_m"),
        "mem_request_mib": d.get("mem_request_mib"),
        "cpu_limit_m": d.get("cpu_limit_m"),
    }
    return out


# --------------------------------------------------------------------- metrics


def _downsample(points: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    if len(points) <= n or n < 2:
        return points[:n] if n >= 1 else []
    step = (len(points) - 1) / (n - 1)
    return [points[round(i * step)] for i in range(n)]


def metrics_summary(m: dict[str, Any], n_points: int) -> dict[str, Any]:
    series = {}
    for name, s in (m.get("series") or {}).items():
        pts = s.get("points") or []
        series[name] = {
            "unit": s.get("unit"),
            "stats": {k: rnd(v, 3) for k, v in (s.get("stats") or {}).items()},
            "samples": len(pts),
            "points": [{"t": p["t"], "v": rnd(p["v"], 3)} for p in _downsample(pts, n_points)],
        }
    return {
        "service": m.get("service"),
        "range": m.get("range"),
        "step_seconds": m.get("step_seconds"),
        "start": m.get("start"),
        "end": m.get("end"),
        "available": m.get("available"),
        "missing_series": m.get("missing") or [],
        "series": series,
    }


# ----------------------------------------------------------------------- costs


def costs_summary(c: dict[str, Any], cfg_items: int) -> dict[str, Any]:
    a = c.get("assumptions") or {}
    rows = [
        {
            "name": s.get("name"),
            "available": s.get("available"),
            "replicas": s.get("replicas"),
            "allocated_monthly": rnd(s.get("allocated_monthly")),
            "used_monthly": rnd(s.get("used_monthly")),
            "unused_monthly": rnd(s.get("unused_monthly")),
            "unused_pct": rnd(s.get("unused_pct"), 1),
            "avg_cpu_m": rnd(s.get("avg_cpu_m")),
        }
        for s in (c.get("services") or [])
    ]
    return {
        "usage_window": c.get("usage_window"),
        "currency": a.get("currency"),
        "pricing_profile": a.get("profile"),
        "billing_basis": a.get("billing_basis"),
        "is_modeled_not_a_bill": True,
        "disclaimer": a.get("disclaimer"),
        "totals": {k: rnd(v) for k, v in (c.get("totals") or {}).items()},
        "services": take(rows, cfg_items),
    }


# ------------------------------------------------------------- recommendations


def _check(c: dict[str, Any], text: int) -> dict[str, Any]:
    return {"name": c.get("name"), "status": c.get("status"), "detail": clean_text(c.get("detail"), text)}


def recommendation(r: dict[str, Any], cfg_items: int, cfg_text: int) -> dict[str, Any]:
    return {
        "id": r.get("id"),
        "service": r.get("service"),
        "type": r.get("type"),
        "summary": clean_text(r.get("summary"), cfg_text),
        "replicas_current": r.get("replicas_current"),
        "replicas_recommended": r.get("replicas_recommended"),
        "risk": r.get("risk"),
        "risk_reasons": [clean_text(x, cfg_text) for x in (r.get("risk_reasons") or [])][:cfg_items],
        "confidence": rnd(r.get("confidence")),
        "confidence_basis": clean_text(r.get("confidence_basis"), cfg_text),
        "execution": r.get("execution"),
        "approval": r.get("approval"),
        "checks": [_check(c, cfg_text) for c in (r.get("checks") or [])][:cfg_items],
        "evidence": [
            {
                "label": e.get("label"),
                "value": rnd(e.get("value")),
                "unit": e.get("unit"),
                "requirement": e.get("requirement"),
                "met": e.get("met"),
            }
            for e in (r.get("evidence") or [])
        ][:cfg_items],
        "cost_impact": r.get("cost_impact"),
        "lookback_minutes": r.get("lookback_minutes"),
        "forecast": r.get("forecast"),
        "generated_at": r.get("generated_at"),
    }


def outcome(o: dict[str, Any], cfg_text: int) -> dict[str, Any]:
    return {
        "service": o.get("service"),
        "outcome": o.get("outcome"),
        "reason": clean_text(o.get("reason"), cfg_text),
        "recommendation_id": o.get("recommendation_id"),
    }


# ----------------------------------------------------------- scaling + auditing


def scaling_action(a: dict[str, Any], cfg_text: int, *, full: bool = False) -> dict[str, Any]:
    d = a.get("decision") or {}
    by = d.get("by") or {}
    out = {
        "id": a.get("id"),
        "ts": a.get("ts"),
        "service": a.get("service"),
        "type": a.get("type"),
        "status": a.get("status"),
        "mode": a.get("mode"),
        "risk": a.get("risk"),
        "change": a.get("change"),
        "decision": {
            "outcome": d.get("outcome"),
            "by_email": clean_text(by.get("email"), cfg_text),
            "by_role": by.get("role"),
            "at": d.get("at"),
            "note": clean_text(d.get("note"), cfg_text),
            "typed_confirmation": d.get("typed_confirmation"),
        },
        "error": clean_text(a.get("error"), cfg_text),
    }
    if full:
        out["policy"] = a.get("policy")
        out["recommendation_id"] = a.get("recommendation_id")
        out["duration_ms"] = a.get("duration_ms")
        out["cost_impact"] = a.get("cost_impact")
        out["timeline"] = [
            {"ts": t.get("ts"), "status": t.get("status"), "detail": clean_text(t.get("detail"), cfg_text)}
            for t in (a.get("timeline") or [])
        ]
    return out


def audit_row(r: dict[str, Any], cfg_text: int) -> dict[str, Any]:
    return {
        "id": r.get("id"),
        "ts": r.get("ts"),
        "type": r.get("type"),
        "outcome": r.get("outcome"),
        "summary": clean_text(r.get("summary"), cfg_text),
        "user_email": clean_text(r.get("user_email"), cfg_text),
        "user_role": r.get("user_role"),
        "target": clean_text(r.get("target"), cfg_text),
    }
