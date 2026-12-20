"""Read-only recommendation endpoints. Nothing here changes the cluster; approving and executing
come later, behind their own endpoints. Recommendations are derived live from Prometheus on every
call and are not stored, so an id identifies "this service, this action, from N to M replicas"."""
import re

from fastapi import APIRouter, Query, Request

from . import rec_cache
from . import recommendations as rec_engine
from .errors import ApiError
from .policy_config import PolicyConfig
from .policy_schemas import Recommendation, RecommendationsResponse
from .routes import _pricing, _profile, _prom, _require_service, _settings

router = APIRouter(prefix="/api", tags=["recommendations"])
_ID = re.compile(r"^rec-[0-9a-f]{10}$")


def _policy(request: Request) -> PolicyConfig:
    return request.app.state.policy


async def _build(request: Request, service: str | None) -> RecommendationsResponse:
    s = _settings(request)
    if service is not None:
        _require_service(s, service)
    svcs = [service] if service else list(s.services)

    async def compute():
        return await rec_engine.build(_prom(request), s, _policy(request), _pricing(request), _profile(request, None), svcs)

    cache = getattr(request.app.state, "rec_cache", None)
    if cache is None:
        cache = request.app.state.rec_cache = rec_cache.SingleFlightCache(rec_cache.ttl_from_env())
    return await cache.get(service or "*", compute)


@router.get("/policy", tags=["policy"])
async def get_policy(request: Request):
    """The rules in force. Every recommendation is the output of exactly these numbers."""
    return _policy(request).public()


@router.get("/recommendations", response_model=RecommendationsResponse)
async def list_recommendations(request: Request, service: str | None = Query(None)):
    return await _build(request, service)


@router.get("/recommendations/{rec_id}", response_model=Recommendation)
async def get_recommendation(rec_id: str, request: Request):
    if not _ID.match(rec_id):
        raise ApiError(404, "recommendation_not_found", "Recommendation ids look like rec-0123456789.")
    result = await _build(request, None)
    for r in result.recommendations:
        if r.id == rec_id:
            return r
    raise ApiError(
        404,
        "recommendation_not_found",
        "No current recommendation has this id. Recommendations are recomputed from live data, "
        "so one may no longer apply.",
    )
