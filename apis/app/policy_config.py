"""Policy configuration loader (policy.yaml). Validated at startup; a bad file stops the app."""
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml


class PolicyConfigError(ValueError):
    pass


_DURATION = re.compile(r"^(\d+)([mh])$")


@dataclass(frozen=True)
class PolicyConfig:
    name: str
    version: int
    lookback_up_min: int
    lookback_down_min: int
    lookback_idle_min: int
    min_coverage: float
    low_cpu_pct: float
    target_cpu_pct: float
    pressure_cpu_pct: float
    idle_cpu_pct: float
    idle_req_rate: float
    frac_down: float
    frac_up: float
    frac_idle: float
    min_replicas_auto: int
    max_replicas: int
    max_step_up: int
    allow_scale_to_zero: bool
    capacity_headroom_pct: float
    auto_execute_low_risk: bool
    forecast_required_for_auto: bool
    confidence_cap_without_forecast: float
    critical_services: tuple[str, ...]

    def public(self) -> dict:
        """What GET /api/policy shows."""
        return {
            "name": self.name,
            "version": self.version,
            "lookback_minutes": {
                "scale_up": self.lookback_up_min,
                "scale_down": self.lookback_down_min,
                "idle": self.lookback_idle_min,
            },
            "min_coverage": self.min_coverage,
            "thresholds": {
                "low_cpu_pct": self.low_cpu_pct,
                "target_cpu_pct": self.target_cpu_pct,
                "pressure_cpu_pct": self.pressure_cpu_pct,
                "idle_cpu_pct": self.idle_cpu_pct,
                "idle_req_rate": self.idle_req_rate,
                "sustained_fraction": {
                    "scale_down": self.frac_down,
                    "scale_up": self.frac_up,
                    "idle": self.frac_idle,
                },
            },
            "replicas": {
                "min_auto": self.min_replicas_auto,
                "max": self.max_replicas,
                "max_step_up": self.max_step_up,
                "allow_scale_to_zero": self.allow_scale_to_zero,
            },
            "capacity": {"headroom_pct": self.capacity_headroom_pct},
            "safety": {
                "auto_execute_low_risk": self.auto_execute_low_risk,
                "forecast_required_for_auto": self.forecast_required_for_auto,
                "confidence_cap_without_forecast": self.confidence_cap_without_forecast,
                "critical_services": list(self.critical_services),
            },
        }


def default_path() -> Path:
    return Path(os.getenv("AKOA_POLICY_FILE", Path(__file__).resolve().parent.parent / "policy.yaml"))


def _minutes(value, where: str) -> int:
    m = _DURATION.match(str(value).strip())
    if not m:
        raise PolicyConfigError(f"{where}: '{value}' is not a duration like 30m or 6h")
    n = int(m.group(1)) * (60 if m.group(2) == "h" else 1)
    if not 2 <= n <= 10080: #change to 5 later 
        raise PolicyConfigError(f"{where}: '{value}' must be between 2m and 7d")
    return n


def _num(d: dict, key: str, where: str, lo: float, hi: float, lo_open: bool = False) -> float:
    try:
        v = float(d[key])
    except (KeyError, TypeError, ValueError):
        raise PolicyConfigError(f"{where}: '{key}' is missing or not a number") from None
    if (v <= lo if lo_open else v < lo) or v > hi:
        raise PolicyConfigError(f"{where}: '{key}' must be {'>' if lo_open else '>='} {lo:g} and <= {hi:g} (got {v:g})")
    return v


def _int(d: dict, key: str, where: str, lo: int, hi: int) -> int:
    v = _num(d, key, where, lo, hi)
    if v != int(v):
        raise PolicyConfigError(f"{where}: '{key}' must be a whole number (got {v:g})")
    return int(v)


def _bool(d: dict, key: str, where: str) -> bool:
    v = d.get(key)
    if not isinstance(v, bool):
        raise PolicyConfigError(f"{where}: '{key}' must be true or false")
    return v


def parse(raw: dict) -> PolicyConfig:
    if not isinstance(raw, dict):
        raise PolicyConfigError("policy file is empty or not a mapping")
    look = raw.get("lookback") or {}
    th = raw.get("thresholds") or {}
    frac = th.get("sustained_fraction") or {}
    rep = raw.get("replicas") or {}
    cap = raw.get("capacity") or {}
    saf = raw.get("safety") or {}

    cfg = PolicyConfig(
        name=str(raw.get("name", "default")),
        version=int(raw.get("version", 1)),
        lookback_up_min=_minutes(look.get("scale_up"), "lookback.scale_up"),
        lookback_down_min=_minutes(look.get("scale_down"), "lookback.scale_down"),
        lookback_idle_min=_minutes(look.get("idle"), "lookback.idle"),
        min_coverage=_num(raw, "min_coverage", "policy", 0, 1, lo_open=True),
        low_cpu_pct=_num(th, "low_cpu_pct", "thresholds", 0, 1000, lo_open=True),
        target_cpu_pct=_num(th, "target_cpu_pct", "thresholds", 0, 1000, lo_open=True),
        pressure_cpu_pct=_num(th, "pressure_cpu_pct", "thresholds", 0, 1000, lo_open=True),
        idle_cpu_pct=_num(th, "idle_cpu_pct", "thresholds", 0, 1000, lo_open=True),
        idle_req_rate=_num(th, "idle_req_rate", "thresholds", 0, 1e6),
        frac_down=_num(frac, "scale_down", "thresholds.sustained_fraction", 0, 1, lo_open=True),
        frac_up=_num(frac, "scale_up", "thresholds.sustained_fraction", 0, 1, lo_open=True),
        frac_idle=_num(frac, "idle", "thresholds.sustained_fraction", 0, 1, lo_open=True),
        min_replicas_auto=_int(rep, "min_auto", "replicas", 1, 1000),
        max_replicas=_int(rep, "max", "replicas", 1, 1000),
        max_step_up=_int(rep, "max_step_up", "replicas", 1, 1000),
        allow_scale_to_zero=_bool(rep, "allow_scale_to_zero", "replicas"),
        capacity_headroom_pct=_num(cap, "headroom_pct", "capacity", 0, 49.999),
        auto_execute_low_risk=_bool(saf, "auto_execute_low_risk", "safety"),
        forecast_required_for_auto=_bool(saf, "forecast_required_for_auto", "safety"),
        confidence_cap_without_forecast=_num(saf, "confidence_cap_without_forecast", "safety", 0, 1, lo_open=True),
        critical_services=tuple(str(x) for x in (saf.get("critical_services") or [])),
    )

    # Cross-field sanity: these orderings are what prevent scale-up/scale-down flapping.
    if not cfg.low_cpu_pct < cfg.target_cpu_pct < cfg.pressure_cpu_pct:
        raise PolicyConfigError(
            "thresholds must satisfy low_cpu_pct < target_cpu_pct < pressure_cpu_pct "
            f"(got {cfg.low_cpu_pct:g}, {cfg.target_cpu_pct:g}, {cfg.pressure_cpu_pct:g})"
        )
    if cfg.idle_cpu_pct > cfg.low_cpu_pct:
        raise PolicyConfigError("idle_cpu_pct must not exceed low_cpu_pct")
    if cfg.max_replicas < cfg.min_replicas_auto:
        raise PolicyConfigError("replicas.max must be >= replicas.min_auto")
    return cfg


def load(path: Path | None = None) -> PolicyConfig:
    path = Path(path) if path else default_path()
    try:
        raw = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise PolicyConfigError(f"policy file not found: {path}") from None
    except yaml.YAMLError as e:
        raise PolicyConfigError(f"policy file is not valid YAML: {e}") from None
    return parse(raw)
