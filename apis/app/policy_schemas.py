"""Response models for recommendations. This is the contract the Recommendations screen codes against."""
from typing import Literal

from pydantic import BaseModel

Risk = Literal["LOW", "MEDIUM", "HIGH"]
RecType = Literal["scale_up", "scale_down", "scale_to_zero"]
# blocked: a policy check failed, cannot be executed. approval_required: a human must approve.
# auto_eligible: could run without a human (only when policy allows it, LOW risk, all checks pass).
Execution = Literal["auto_eligible", "approval_required", "blocked"]


class EvidenceItem(BaseModel):
    key: str
    label: str
    value: float | str | None
    unit: str = ""
    requirement: str | None = None  # the rule's threshold, e.g. ">= 90%"
    met: bool | None = None  # None = informational, no threshold


class PolicyCheck(BaseModel):
    id: str
    name: str
    status: Literal["pass", "fail", "unknown"]
    detail: str


class Approval(BaseModel):
    required: bool
    level: Literal["none", "engineer", "admin"]
    typed_confirmation: str | None = None  # the exact phrase the user must type (HIGH risk only)


class CostImpact(BaseModel):
    currency: Literal["INR", "USD"]
    profile: str
    monthly_current: float
    monthly_new: float
    monthly_delta: float  # negative = saving
    pct_change: float | None


class ForecastInfo(BaseModel):
    status: Literal["unavailable", "available"] = "unavailable"
    note: str = "Load forecasting is not enabled yet, so predicted demand is not part of these decisions."


class Recommendation(BaseModel):
    id: str
    service: str
    type: RecType
    title: str
    summary: str  # "AKOA recommends ... because ..." (never "AI says")
    replicas_current: float
    replicas_recommended: int
    risk: Risk
    risk_reasons: list[str]
    confidence: float  # 0..1, measured from the data (see confidence_basis)
    confidence_basis: str
    execution: Execution
    approval: Approval
    checks: list[PolicyCheck]
    evidence: list[EvidenceItem]
    cost_impact: CostImpact | None
    lookback_minutes: int
    forecast: ForecastInfo
    generated_at: str


class ServiceOutcome(BaseModel):
    service: str
    outcome: Literal["recommendation", "no_action", "insufficient_data"]
    reason: str
    recommendation_id: str | None = None


class RecommendationsResponse(BaseModel):
    generated_at: str
    policy: str  # "<name> v<version>"
    forecast: ForecastInfo
    recommendations: list[Recommendation]
    outcomes: list[ServiceOutcome]  # one per service, so "no action" is explained too
