"""Request/response models for approving, rejecting and viewing scaling actions."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .policy_schemas import CostImpact, EvidenceItem, RecType, Risk

Status = Literal[
    "approved",    # transient: approved, not applied yet
    "executed",    # transient: scale call accepted, waiting for the Deployment to settle
    "verified",    # final: applied and the Deployment settled at the target
    "unverified",  # final: applied, but the Deployment had not settled when the wait ended
    "failed",      # final: not applied, or the change could not be sent
    "dry_run",     # final: approved and recorded, nothing was sent to Kubernetes
    "rejected",    # final: a person declined it
]


class ApproveRequest(BaseModel):
    service: str | None = Field(None, max_length=63, description="Narrows the live re-check to one service (faster)")
    confirmation: str | None = Field(None, max_length=120, description="The typed phrase, required for HIGH risk")
    note: str | None = Field(None, max_length=500)


class RejectRequest(BaseModel):
    service: str | None = Field(None, max_length=63)
    reason: str = Field(min_length=3, max_length=500)


class Actor(BaseModel):
    id: str
    email: str
    role: str


class Decision(BaseModel):
    outcome: Literal["approved", "rejected"]
    by: Actor
    at: str
    note: str | None
    typed_confirmation: bool


class Change(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    verb: str
    resource: str
    field: str
    from_: int = Field(alias="from")
    to: int


class TimelineEntry(BaseModel):
    ts: str
    status: Status
    detail: str


class ScalingAction(BaseModel):
    id: str
    ts: str
    type: RecType
    status: Status
    service: str
    recommendation_id: str
    policy: str
    risk: Risk
    mode: Literal["dry_run", "live"]
    summary: str
    change: Change
    evidence: list[EvidenceItem]
    cost_impact: CostImpact | None
    decision: Decision
    error: str | None
    duration_ms: int | None
    timeline: list[TimelineEntry]


class ScalingActionsResponse(BaseModel):
    items: list[ScalingAction]
    total: int
    next_cursor: str | None


class ExecutionInfo(BaseModel):
    mode: Literal["dry_run", "live"]
    verify_timeout_s: float
    cooldown_min: int
