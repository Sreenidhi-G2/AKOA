"""Short-lived cache + single-flight for the recommendation computation.

Computing recommendations asks Prometheus ~140 questions, several over 6-hour windows. Without this, every
browser tab or page refresh repeats that work, and under load the pile-up slows Prometheus until even the
cheap live-telemetry queries time out (HTTP 503). Now:
  * concurrent identical requests share ONE computation (single-flight), and
  * a successful result is reused for AKOA_RECOMMENDATIONS_TTL_S seconds (default 15; 0 = no reuse).
Errors are never cached. Approving an action does NOT use this cache: it always recomputes from live data.
"""
import asyncio
import logging
import os
import time

log = logging.getLogger("akoa.recommendations")
DEFAULT_TTL_S = 15.0


def ttl_from_env(env=None) -> float:
    raw = (os.environ if env is None else env).get("AKOA_RECOMMENDATIONS_TTL_S")
    if raw in (None, ""):
        return DEFAULT_TTL_S
    try:
        v = float(raw)
        if 0 <= v <= 300:
            return v
    except ValueError:
        pass
    log.warning("AKOA_RECOMMENDATIONS_TTL_S=%r is invalid (use 0-300); using %gs.", raw, DEFAULT_TTL_S)
    return DEFAULT_TTL_S


class SingleFlightCache:
    def __init__(self, ttl_s: float):
        self.ttl = ttl_s
        self._values: dict[str, tuple[float, object]] = {}
        self._inflight: dict[str, asyncio.Future] = {}

    async def _run(self, key: str, factory):
        try:
            value = await factory()
            if self.ttl > 0:
                self._values[key] = (time.monotonic(), value)
            return value
        finally:
            self._inflight.pop(key, None)

    async def get(self, key: str, factory):
        hit = self._values.get(key)
        if hit and self.ttl > 0 and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._run(key, factory))
            self._inflight[key] = task
        # shield: one caller giving up (browser closed) must not cancel the work the others are waiting on
        return await asyncio.shield(task)
