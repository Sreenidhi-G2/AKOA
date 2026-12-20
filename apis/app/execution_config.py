"""How the approve/execute pipeline behaves, from environment variables. Validated at startup.

AKOA_EXECUTION_MODE   dry_run (default) | live
    dry_run: approvals are checked and recorded exactly as in live mode, but NOTHING is sent to Kubernetes.
    live:    an approved action scales the Deployment through the Kubernetes API.
AKOA_VERIFY_TIMEOUT_S how long to wait for the Deployment to settle after scaling (default 60)
AKOA_VERIFY_POLL_S    how often to check (default 2)
AKOA_COOLDOWN_MIN     minimum minutes between two APPLIED changes to the same service (default 10)
"""
import os
from dataclasses import dataclass
from typing import Literal


class ExecutionConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ExecutionConfig:
    mode: Literal["dry_run", "live"] = "dry_run"
    verify_timeout_s: float = 60.0
    verify_poll_s: float = 2.0
    cooldown_min: int = 10

    def public(self) -> dict:
        return {"mode": self.mode, "verify_timeout_s": self.verify_timeout_s, "cooldown_min": self.cooldown_min}


def _num(env, key: str, default: float, lo: float, hi: float) -> float:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        v = float(raw)
    except ValueError:
        raise ExecutionConfigError(f"{key} must be a number.") from None
    if not lo <= v <= hi:
        raise ExecutionConfigError(f"{key} must be between {lo:g} and {hi:g}.")
    return v


def load_execution_config(env: dict | None = None) -> ExecutionConfig:
    env = os.environ if env is None else env
    mode = (env.get("AKOA_EXECUTION_MODE") or "dry_run").strip().lower()
    if mode not in ("dry_run", "live"):
        raise ExecutionConfigError("AKOA_EXECUTION_MODE must be 'dry_run' or 'live'.")
    return ExecutionConfig(
        mode=mode,  # type: ignore[arg-type]
        verify_timeout_s=_num(env, "AKOA_VERIFY_TIMEOUT_S", 60.0, 0.0, 600.0),
        verify_poll_s=_num(env, "AKOA_VERIFY_POLL_S", 2.0, 0.01, 60.0),
        cooldown_min=int(_num(env, "AKOA_COOLDOWN_MIN", 10, 0, 1440)),
    )
