"""Tokens and the dependencies that protect routes.

A token is a signed JWT (HS256). It only says "this user, issued at this time"; on every request the
user is loaded from MongoDB and their CURRENT role, active flag and token_version are used. So
disabling a user, changing their role, or changing their password takes effect immediately.
"""
import time

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .accounts_config import AccountsConfig
from .errors import ApiError
from .store import Store

ISSUER = "akoa"
ROLE_RANK = {"viewer": 1, "engineer": 2, "admin": 3}
bearer = HTTPBearer(auto_error=False, description="Token from POST /api/auth/login")


def make_token(cfg: AccountsConfig, user: dict) -> tuple[str, int]:
    now = int(time.time())
    ttl = cfg.jwt_ttl_min * 60
    claims = {"iss": ISSUER, "sub": user["_id"], "role": user["role"], "tv": user["token_version"],
              "iat": now, "exp": now + ttl}
    return jwt.encode(claims, cfg.jwt_secret, algorithm="HS256"), ttl


def _unauth(message: str = "Sign in to continue.") -> ApiError:
    return ApiError(401, "not_authenticated", message)


async def get_store(request: Request) -> Store:
    store: Store = request.app.state.store
    await store.ready()
    return store


async def current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    store: Store = Depends(get_store),
) -> dict:
    if creds is None:
        raise _unauth()
    cfg: AccountsConfig = request.app.state.accounts
    try:
        claims = jwt.decode(creds.credentials, cfg.jwt_secret, algorithms=["HS256"], issuer=ISSUER,
                            options={"require": ["exp", "sub", "tv"]})
    except jwt.ExpiredSignatureError:
        raise _unauth("Your session has expired. Sign in again.") from None
    except jwt.InvalidTokenError:
        raise _unauth("Invalid sign-in token.") from None
    user = await store.get_user(claims["sub"])
    if user is None or not user["active"] or user["token_version"] != claims["tv"]:
        raise _unauth("Your session is no longer valid. Sign in again.")
    return user


def require_role(minimum: str):
    async def dep(user: dict = Depends(current_user)) -> dict:
        if ROLE_RANK[user["role"]] < ROLE_RANK[minimum]:
            raise ApiError(403, "forbidden", f"This action needs the '{minimum}' role.")
        return user

    return dep


async def guard_if_enabled(request: Request) -> None:
    """Router-level guard for the telemetry/cost/policy routes. Off unless AKOA_REQUIRE_AUTH=true."""
    if not request.app.state.accounts.require_auth or request.url.path == "/api/health":
        return
    store = await get_store(request)
    await current_user(request, await bearer(request), store)
