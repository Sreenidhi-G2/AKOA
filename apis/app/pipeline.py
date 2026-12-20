"""Approve / reject / execute. The only path from a recommendation to a cluster change.

Order of every approval (each step can stop it, and nothing is sent to Kubernetes before the last one):
  1. the recommendation is recomputed from live data and must still exist with the same id;
  2. policy checks must not have blocked it;
  3. the user's role must be enough (admin + typed phrase for HIGH risk);
  4. hard safety rules, re-checked here independently of the policy engine;
  5. cooldown since the last applied change to that service (live mode);
  6. compare-and-set: the Deployment must still have the replica count the recommendation saw (live mode);
  7. only then is the approval recorded and, in live mode, the scale call made and verified.
One approval per service at a time. Dry-run mode (the default) does steps 1-4 and records everything,
but has no way to reach the cluster at all.
"""
import asyncio
import time
from datetime import datetime, timezone

from .errors import ApiError
from .execution_config import ExecutionConfig
from .pipeline_schemas import ApproveRequest, RejectRequest, ScalingAction
from .policy_config import PolicyConfig
from .policy_schemas import Recommendation
from .scaler import ScaleError, Scaler
from .scaling_store import ScalingStore
from .security import ROLE_RANK
from .store import Store, new_id, now


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def check_safe_change(rec: Recommendation, policy: PolicyConfig) -> None:
    """Hard invariants, enforced again here even though the policy engine already follows them."""
    cur, target = int(rec.replicas_current), rec.replicas_recommended
    if rec.type == "scale_to_zero":
        if not (target == 0 and rec.risk == "HIGH" and rec.approval.level == "admin" and rec.approval.typed_confirmation):
            raise ApiError(409, "unsafe_change", "Scaling to zero is only allowed as a HIGH-risk action with admin approval and a typed confirmation.")
        return
    if target < policy.min_replicas_auto:
        raise ApiError(409, "unsafe_change", f"A change may not go below {policy.min_replicas_auto} replica(s).")
    if target > policy.max_replicas:
        raise ApiError(409, "unsafe_change", f"A change may not go above {policy.max_replicas} replicas.")
    if rec.type == "scale_up" and target <= cur:
        raise ApiError(409, "unsafe_change", "A scale-up must increase the replica count.")
    if rec.type == "scale_down" and target >= cur:
        raise ApiError(409, "unsafe_change", "A scale-down must decrease the replica count.")


def to_model(doc: dict) -> ScalingAction:
    return ScalingAction.model_validate({**doc, "id": doc["_id"]})


class Pipeline:
    def __init__(self, store: Store, scaling: ScalingStore, scaler: Scaler | None, cfg: ExecutionConfig, policy: PolicyConfig):
        self.store, self.scaling, self.scaler, self.cfg, self.policy = store, scaling, scaler, cfg, policy
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, service: str) -> asyncio.Lock:
        return self._locks.setdefault(service, asyncio.Lock())

    # ------------------------------------------------------------ checks
    def _authorize(self, rec: Recommendation, user: dict, confirmation: str | None) -> None:
        if rec.execution == "blocked":
            failed = [c.name for c in rec.checks if c.status == "fail"]
            raise ApiError(409, "blocked", "Policy blocks this action: " + "; ".join(failed or ["a check failed"]) + ".")
        need = rec.approval.level if rec.approval.level != "none" else "engineer"
        if ROLE_RANK[user["role"]] < ROLE_RANK[need]:
            raise ApiError(403, "forbidden", f"Approving a {rec.risk}-risk action needs the '{need}' role.")
        phrase = rec.approval.typed_confirmation
        if phrase and (confirmation or "").strip() != phrase:
            raise ApiError(422, "confirmation_mismatch", f"Type exactly '{phrase}' to confirm this {rec.risk}-risk action.")

    async def _check_cooldown(self, service: str) -> None:
        if self.cfg.mode != "live" or self.cfg.cooldown_min <= 0:
            return
        last = await self.scaling.last_applied_at(service)
        if not last:
            return
        wait = self.cfg.cooldown_min * 60 - (datetime.now(timezone.utc) - _parse(last)).total_seconds()
        if wait > 0:
            raise ApiError(409, "cooldown", f"'{service}' was changed recently. Wait about {int(wait // 60) + 1} more minute(s) before another change.")

    # ------------------------------------------------------------ records
    def _new_doc(self, rec: Recommendation, user: dict, status: str, note: str | None, typed: bool, outcome: str) -> dict:
        ts = now()
        return {
            "_id": new_id(), "ts": ts, "type": rec.type, "status": status, "service": rec.service,
            "recommendation_id": rec.id, "policy": f"{self.policy.name} v{self.policy.version}",
            "risk": rec.risk, "mode": self.cfg.mode, "summary": rec.summary,
            "change": {"verb": "scale", "resource": f"deployment/{rec.service}", "field": "spec.replicas",
                       "from": int(rec.replicas_current), "to": rec.replicas_recommended},
            "evidence": [e.model_dump() for e in rec.evidence],
            "cost_impact": rec.cost_impact.model_dump() if rec.cost_impact else None,
            "decision": {"outcome": outcome, "by": {"id": user["_id"], "email": user["email"], "role": user["role"]},
                         "at": ts, "note": note, "typed_confirmation": typed},
            "error": None, "duration_ms": None, "applied_at": None, "timeline": [],
        }

    async def _audit(self, doc: dict, user: dict, kind: str, ok: bool, text: str, ip: str | None) -> None:
        c = doc["change"]
        await self.store.record(
            f"scaling.{kind}", "success" if ok else "failure", text, user=user, target=doc["service"], ip=ip,
            detail={"action_id": doc["_id"], "recommendation_id": doc["recommendation_id"], "type": doc["type"],
                    "risk": doc["risk"], "mode": doc["mode"], "from": c["from"], "to": c["to"],
                    "why": doc["summary"]},
        )

    async def _step(self, doc: dict, user: dict, status: str, detail: str, ip: str | None, *, ok: bool = True,
                    fields: dict | None = None) -> None:
        entry = {"ts": now(), "status": status, "detail": detail}
        await self.scaling.update(doc["_id"], {"status": status, **(fields or {})}, entry)
        doc["status"] = status
        doc.update(fields or {})
        doc["timeline"].append(entry)
        await self._audit(doc, user, status, ok, detail, ip)

    # ------------------------------------------------------------ approve
    async def approve(self, rec: Recommendation, user: dict, body: ApproveRequest, ip: str | None) -> ScalingAction:
        lock = self.lock_for(rec.service)
        if lock.locked():
            raise ApiError(409, "action_in_progress", f"Another action on '{rec.service}' is being processed. Try again shortly.")
        async with lock:
            self._authorize(rec, user, body.confirmation)
            check_safe_change(rec, self.policy)
            await self._check_cooldown(rec.service)
            live = self.cfg.mode == "live"
            if live:
                try:
                    current = await self.scaler.current_replicas(rec.service)
                except ScaleError as e:
                    raise ApiError(503, "kubernetes_unavailable", str(e)) from None
                if current != int(rec.replicas_current):
                    raise ApiError(409, "stale_recommendation",
                                   f"'{rec.service}' now has {current} replica(s), not {int(rec.replicas_current)}. Nothing was changed; review the new recommendation.")

            c = (int(rec.replicas_current), rec.replicas_recommended)
            doc = self._new_doc(rec, user, "approved", (body.note or None), bool(rec.approval.typed_confirmation), "approved")
            await self.scaling.insert(doc)
            await self._step(doc, user, "approved", f"{user['email']} approved scaling {rec.service} from {c[0]} to {c[1]} replicas.", ip)

            if not live:
                await self._step(doc, user, "dry_run", "Dry-run mode: approval recorded, nothing was sent to Kubernetes.", ip)
                return to_model(doc)

            t0 = time.monotonic()
            try:
                await self.scaler.scale(rec.service, c[1])
            except ScaleError as e:
                await self._step(doc, user, "failed", f"Could not scale {rec.service}: {e}", ip, ok=False, fields={"error": str(e)})
                return to_model(doc)
            await self._step(doc, user, "executed", f"Scale request accepted: {rec.service} {c[0]} -> {c[1]} replicas.", ip,
                             fields={"applied_at": now()})

            deadline = t0 + self.cfg.verify_timeout_s
            while True:
                try:
                    settled = await self.scaler.is_settled(rec.service, c[1])
                except ScaleError:
                    settled = False
                if settled:
                    ms = int((time.monotonic() - t0) * 1000)
                    await self._step(doc, user, "verified", f"{rec.service} settled at {c[1]} replicas after {ms} ms.", ip, fields={"duration_ms": ms})
                    break
                if time.monotonic() >= deadline:
                    ms = int((time.monotonic() - t0) * 1000)
                    msg = f"{rec.service} had not settled at {c[1]} replicas after {self.cfg.verify_timeout_s:g}s. The change WAS applied; check the Deployment."
                    await self._step(doc, user, "unverified", msg, ip, ok=False, fields={"duration_ms": ms, "error": msg})
                    break
                await asyncio.sleep(self.cfg.verify_poll_s)
            return to_model(doc)

    # ------------------------------------------------------------ reject
    async def reject(self, rec: Recommendation, user: dict, body: RejectRequest, ip: str | None) -> ScalingAction:
        doc = self._new_doc(rec, user, "rejected", body.reason, False, "rejected")
        await self.scaling.insert(doc)
        await self._step(doc, user, "rejected", f"{user['email']} rejected scaling {rec.service}: {body.reason}", ip)
        return to_model(doc)
