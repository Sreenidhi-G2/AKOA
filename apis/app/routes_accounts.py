"""Sign-in, profile, settings, action history and user management. All data lives in MongoDB."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request

from . import passwords
from .account_schemas import (
    ActionRecord, ActionsResponse, LoginRequest, LoginResponse, PasswordChange, ProfileUpdate,
    SettingsResponse, SettingsUpdate, SettingsValues, User, UserCreate, UsersResponse, UserUpdate,
)
from .errors import ApiError
from .security import current_user, get_store, make_token, require_role
from .store import Store, now

router = APIRouter(prefix="/api", tags=["accounts"])

MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15
_DUMMY_HASH = passwords.hash_password("not-a-real-password")  # equalizes timing for unknown emails
BAD_LOGIN = ApiError(401, "invalid_credentials", "Invalid email or password.")


def public(u: dict) -> User:
    return User(id=u["_id"], email=u["email"], name=u["name"], role=u["role"], active=u["active"],
                created_at=u["created_at"], last_login_at=u.get("last_login_at"))


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _weak(password: str, email: str, name: str) -> ApiError | None:
    msg = passwords.check_password_rules(password, email, name)
    return ApiError(422, "weak_password", msg) if msg else None


def _token_response(request: Request, user: dict) -> LoginResponse:
    token, ttl = make_token(request.app.state.accounts, user)
    return LoginResponse(access_token=token, expires_in=ttl, user=public(user))


# ------------------------------------------------------------------ auth
@router.post("/auth/login", response_model=LoginResponse)
async def login(body: LoginRequest, request: Request, store: Store = Depends(get_store)):
    email, ip = body.email.strip().lower(), _ip(request)
    user = await store.get_user_by_email(email)
    if user is None:
        passwords.verify_password(body.password, _DUMMY_HASH)
        await store.record("auth.login", "failure", "Sign-in failed (unknown email)", email=email, ip=ip)
        raise BAD_LOGIN

    locked = user.get("locked_until")
    if locked and locked > now():
        await store.record("auth.login", "failure", "Sign-in blocked: account temporarily locked", user, ip=ip)
        raise ApiError(429, "account_locked",
                       f"Too many failed attempts. Try again after {locked}.")

    if not passwords.verify_password(body.password, user["password_hash"]) or not user["active"]:
        newly_locked = await store.register_failed_login(user, MAX_FAILED_LOGINS, LOCK_MINUTES)
        why = "account locked after repeated failures" if newly_locked else "wrong password or disabled account"
        await store.record("auth.login", "failure", f"Sign-in failed ({why})", user, ip=ip)
        raise BAD_LOGIN

    ts = now()
    await store.update_user(user["_id"], {"failed_logins": 0, "locked_until": None, "last_login_at": ts})
    user.update(last_login_at=ts)
    await store.record("auth.login", "success", "Signed in", user, ip=ip)
    return _token_response(request, user)


@router.post("/auth/logout")
async def logout(request: Request, user: dict = Depends(current_user), store: Store = Depends(get_store)):
    """Tokens are stateless: the client discards its token. This records the sign-out."""
    await store.record("auth.logout", "success", "Signed out", user, ip=_ip(request))
    return {"status": "ok"}


# ------------------------------------------------------------------ profile
@router.get("/me", response_model=User)
async def me(user: dict = Depends(current_user)):
    return public(user)


@router.patch("/me", response_model=User)
async def update_me(body: ProfileUpdate, request: Request, user: dict = Depends(current_user),
                    store: Store = Depends(get_store)):
    before = user["name"]
    await store.update_user(user["_id"], {"name": body.name})
    user["name"] = body.name
    await store.record("profile.update", "success", "Updated profile name", user,
                       detail={"from": before, "to": body.name}, ip=_ip(request))
    return public(user)


@router.post("/me/password", response_model=LoginResponse)
async def change_password(body: PasswordChange, request: Request, user: dict = Depends(current_user),
                          store: Store = Depends(get_store)):
    ip = _ip(request)
    if not passwords.verify_password(body.current_password, user["password_hash"]):
        await store.record("password.change", "failure", "Password change failed (wrong current password)", user, ip=ip)
        raise ApiError(403, "wrong_password", "Current password is incorrect.")
    if (err := _weak(body.new_password, user["email"], user["name"])):
        await store.record("password.change", "failure", "Password change rejected (weak password)", user, ip=ip)
        raise err
    await store.update_user(user["_id"], {"password_hash": passwords.hash_password(body.new_password)}, bump_token=True)
    user = await store.get_user(user["_id"])
    await store.record("password.change", "success", "Changed password; other sessions signed out", user, ip=ip)
    return _token_response(request, user)  # fresh token: this session continues, all older ones stop working


# ------------------------------------------------------------------ settings
def _settings_response(doc: dict | None) -> SettingsResponse:
    if doc is None:
        return SettingsResponse(updated_at=None)
    values = SettingsValues(**{k: doc[k] for k in SettingsValues.model_fields if k in doc})
    return SettingsResponse(**values.model_dump(), updated_at=doc.get("updated_at"))


@router.get("/settings", response_model=SettingsResponse)
async def get_settings(user: dict = Depends(current_user), store: Store = Depends(get_store)):
    return _settings_response(await store.get_settings(user["_id"]))


@router.patch("/settings", response_model=SettingsResponse)
async def update_settings(body: SettingsUpdate, request: Request, user: dict = Depends(current_user),
                          store: Store = Depends(get_store)):
    stored = await store.get_settings(user["_id"])
    current = _settings_response(stored).model_dump(include=set(SettingsValues.model_fields))
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if (n := changes.pop("notifications", None)):
        current["notifications"] = {**current["notifications"], **n}
        changes["notifications"] = n
    for k, v in changes.items():
        if k != "notifications":
            current[k] = v
    new = SettingsValues(**current)  # re-validates the merged result
    ts = await store.save_settings(user["_id"], new.model_dump())
    await store.record("settings.update", "success", "Updated settings: " + (", ".join(sorted(changes)) or "no changes"),
                       user, detail={"changed": changes}, ip=_ip(request))
    return SettingsResponse(**new.model_dump(), updated_at=ts)


# ------------------------------------------------------------------ action history
@router.get("/actions", response_model=ActionsResponse)
async def list_actions(
    user: dict = Depends(current_user),
    store: Store = Depends(get_store),
    type: str | None = Query(None, max_length=60, description="Type or prefix, e.g. 'settings' or 'auth.login'"),
    outcome: str | None = Query(None, pattern="^(success|failure)$"),
    user_id: str | None = Query(None, description="Admins only: filter to one user"),
    since: str | None = Query(None, description="ISO time; only entries at or after it"),
    cursor: str | None = Query(None, max_length=120),
    limit: int = Query(50, ge=1, le=200),
):
    """Newest first. Everyone sees their own history; admins see everyone's."""
    if since:
        try:
            datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(422, "invalid_since", "'since' must be an ISO date or time.") from None
    scope = user["_id"]
    if user["role"] == "admin":
        scope = user_id  # None = everyone
    elif user_id and user_id != user["_id"]:
        raise ApiError(403, "forbidden", "You can only view your own action history.")
    rows, total = await store.list_actions(user_id=scope, type_prefix=type, outcome=outcome, since=since,
                                           cursor=cursor, limit=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    items = [ActionRecord(id=r["_id"], **{k: r.get(k) for k in
             ("ts", "type", "outcome", "summary", "user_id", "user_email", "user_role", "target", "ip")},
             detail=r.get("detail") or {}) for r in rows]
    nxt = f"{rows[-1]['ts']}|{rows[-1]['_id']}" if more and rows else None
    return ActionsResponse(items=items, total=total, next_cursor=nxt)


# ------------------------------------------------------------------ user management (admin)
@router.get("/users", response_model=UsersResponse)
async def list_users(_: dict = Depends(require_role("admin")), store: Store = Depends(get_store)):
    return UsersResponse(users=[public(u) for u in await store.list_users()])


@router.post("/users", response_model=User, status_code=201)
async def create_user(body: UserCreate, request: Request, admin: dict = Depends(require_role("admin")),
                      store: Store = Depends(get_store)):
    if (err := _weak(body.password, body.email, body.name)):
        raise err
    user = await store.create_user(body.email, body.name, body.role, body.password)
    await store.record("user.create", "success", f"Created {body.role} account for {body.email}", admin,
                       target=user["_id"], detail={"role": body.role}, ip=_ip(request))
    return public(user)


@router.patch("/users/{user_id}", response_model=User)
async def update_user(user_id: str, body: UserUpdate, request: Request,
                      admin: dict = Depends(require_role("admin")), store: Store = Depends(get_store)):
    target = await store.get_user(user_id)
    if target is None:
        raise ApiError(404, "user_not_found", "No such user.")
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if user_id == admin["_id"] and (changes.get("role", "admin") != "admin" or changes.get("active") is False):
        raise ApiError(409, "self_lockout", "You can't remove your own admin access or disable yourself.")
    if "password" in changes:
        if (err := _weak(changes["password"], target["email"], changes.get("name", target["name"]))):
            raise err
        changes["password_hash"] = passwords.hash_password(changes.pop("password"))
    sensitive = any(k in changes for k in ("role", "active", "password_hash"))
    if changes.get("active") is True:
        changes.update(failed_logins=0, locked_until=None)
    if changes:
        await store.update_user(user_id, changes, bump_token=sensitive)
    updated = await store.get_user(user_id)
    shown = sorted(k for k in changes if k not in ("password_hash", "failed_logins", "locked_until"))
    if "password_hash" in changes:
        shown.append("password")
    await store.record("user.update", "success", f"Updated {target['email']}: " + (", ".join(shown) or "no changes"),
                       admin, target=user_id,
                       detail={k: v for k, v in changes.items() if k in ("role", "active", "name")}, ip=_ip(request))
    return public(updated)
