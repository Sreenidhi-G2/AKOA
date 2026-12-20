"""Approve / reject recommendations and read the resulting scaling actions."""
import re

from fastapi import APIRouter, Depends, Query, Request

from . import recommendations as rec_engine
from .errors import ApiError
from .pipeline import Pipeline, to_model
from .pipeline_schemas import ApproveRequest, ExecutionInfo, RejectRequest, ScalingAction, ScalingActionsResponse, Status
from .policy_schemas import Recommendation
from .routes import _pricing, _profile, _prom, _require_service, _settings
from .security import current_user, get_store, require_role
from .store import Store

router = APIRouter(prefix="/api", tags=["pipeline"])
_REC_ID = re.compile(r"^rec-[0-9a-f]{10}$")
_ACTION_ID = re.compile(r"^[0-9a-f]{32}$")


def _pipeline(request: Request) -> Pipeline:
    return request.app.state.pipeline


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _find(request: Request, rec_id: str, service: str | None) -> Recommendation:
    """Recompute from live data. If the recommendation is gone or different, its id no longer matches."""
    if not _REC_ID.match(rec_id):
        raise ApiError(404, "recommendation_not_found", "Recommendation ids look like rec-0123456789.")
    s = _settings(request)
    if service is not None:
        _require_service(s, service)
    svcs = [service] if service else list(s.services)
    result = await rec_engine.build(_prom(request), s, request.app.state.policy, _pricing(request), _profile(request, None), svcs)
    for r in result.recommendations:
        if r.id == rec_id:
            return r
    raise ApiError(409, "recommendation_changed",
                   "This recommendation no longer applies (the data changed). Nothing was done; reload the recommendations.")


@router.post("/recommendations/{rec_id}/approve", response_model=ScalingAction)
async def approve(rec_id: str, request: Request, body: ApproveRequest | None = None,
                  user: dict = Depends(require_role("engineer")), _s: Store = Depends(get_store)):
    body = body or ApproveRequest()
    rec = await _find(request, rec_id, body.service)
    return await _pipeline(request).approve(rec, user, body, _ip(request))


@router.post("/recommendations/{rec_id}/reject", response_model=ScalingAction)
async def reject(rec_id: str, body: RejectRequest, request: Request,
                 user: dict = Depends(require_role("engineer")), _s: Store = Depends(get_store)):
    rec = await _find(request, rec_id, body.service)
    return await _pipeline(request).reject(rec, user, body, _ip(request))


@router.get("/scaling-actions", response_model=ScalingActionsResponse)
async def list_scaling_actions(
    request: Request,
    _u: dict = Depends(current_user),
    service: str | None = Query(None, max_length=63, pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"),
    status: Status | None = None,
    cursor: str | None = Query(None, max_length=120),
    limit: int = Query(50, ge=1, le=200),
):
    p = _pipeline(request)
    rows, total = await p.scaling.list(service=service, status=status, cursor=cursor, limit=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = f"{rows[-1]['ts']}|{rows[-1]['_id']}" if more and rows else None
    return ScalingActionsResponse(items=[to_model(r) for r in rows], total=total, next_cursor=nxt)


@router.get("/scaling-actions/{action_id}", response_model=ScalingAction)
async def get_scaling_action(action_id: str, request: Request, _u: dict = Depends(current_user)):
    doc = await _pipeline(request).scaling.get(action_id) if _ACTION_ID.match(action_id) else None
    if doc is None:
        raise ApiError(404, "action_not_found", "No scaling action has this id.")
    return to_model(doc)


@router.get("/execution", response_model=ExecutionInfo)
async def execution_info(request: Request, _u: dict = Depends(current_user)):
    """Lets the UI show a clear DRY RUN / LIVE banner."""
    return ExecutionInfo(**_pipeline(request).cfg.public())
