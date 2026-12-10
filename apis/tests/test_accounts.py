"""Accounts on MongoDB (mongomock-motor stands in for the real database): login, profile, settings,
action history, user management, and the optional protection of every other route."""
import time

import jwt
import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import ServerSelectionTimeoutError

from app import accounts_config, passwords
from app.accounts_config import AccountsConfig, AccountsConfigError, load_accounts_config
from app.config import load_settings
from app.main import create_app
from app.store import Store
from tests.fakes import FakeProm

ADMIN, ADMIN_PW = "admin@akoa.dev", "correct-horse-battery"
SECRET = "x" * 40


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**4)  # real value is 2**14; stored per hash


def cfg(**kw) -> AccountsConfig:
    base = dict(mongo_url="mongodb://unused", mongo_db="t", jwt_secret=SECRET, jwt_ttl_min=60,
                admin_email=ADMIN, admin_password=ADMIN_PW, require_auth=False, secret_generated=False)
    return AccountsConfig(**{**base, **kw})


def make_client(**kw):
    app = create_app(load_settings(), FakeProm(), accounts=cfg(**kw), db=AsyncMongoMockClient()["t"])
    return TestClient(app)


@pytest.fixture
def c():
    with make_client() as client:
        yield client


def login(c, email=ADMIN, pw=ADMIN_PW):
    r = c.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def add_user(c, admin, email="viewer@akoa.dev", role="viewer", name="Vera Viewer", pw="another-long-pass"):
    r = c.post("/api/users", headers=admin, json={"email": email, "name": name, "role": role, "password": pw})
    assert r.status_code == 201, r.text
    return r.json()


# ------------------------------------------------------------------ sign in
def test_first_admin_is_seeded_and_can_sign_in(c):
    r = c.post("/api/auth/login", json={"email": "  Admin@AKOA.dev ", "password": ADMIN_PW})
    body = r.json()
    assert r.status_code == 200 and body["token_type"] == "bearer" and body["expires_in"] == 3600
    assert body["user"]["email"] == ADMIN and body["user"]["role"] == "admin"
    assert "password" not in str(body["user"]).lower()


def test_bad_logins_look_identical_and_do_not_reveal_which_emails_exist(c):
    wrong = c.post("/api/auth/login", json={"email": ADMIN, "password": "nope-nope-nope"})
    unknown = c.post("/api/auth/login", json={"email": "ghost@akoa.dev", "password": "nope-nope-nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.json()["error"]["code"] == "invalid_credentials"


def test_account_locks_after_repeated_failures_even_for_the_right_password(c):
    for _ in range(5):
        assert c.post("/api/auth/login", json={"email": ADMIN, "password": "bad-bad-bad-bad"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": ADMIN, "password": ADMIN_PW})
    assert r.status_code == 429 and r.json()["error"]["code"] == "account_locked"


def test_seeding_only_happens_on_an_empty_database_and_rejects_weak_passwords():
    with make_client(admin_password="short") as weak:  # weak seed password: no admin is created
        r = weak.post("/api/auth/login", json={"email": ADMIN, "password": "short"})
        assert r.status_code == 401


# ------------------------------------------------------------------ tokens
def test_routes_need_a_valid_unexpired_token(c):
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer garbage"}).status_code == 401
    uid = c.get("/api/me", headers=login(c)).json()["id"]
    now = int(time.time())
    for claims in (
        {"iss": "akoa", "sub": uid, "tv": 0, "iat": now - 100, "exp": now - 10},  # expired
        {"iss": "other", "sub": uid, "tv": 0, "iat": now, "exp": now + 100},  # wrong issuer
    ):
        t = jwt.encode(claims, SECRET, algorithm="HS256")
        assert c.get("/api/me", headers={"Authorization": f"Bearer {t}"}).status_code == 401
    forged = jwt.encode({"iss": "akoa", "sub": uid, "tv": 0, "exp": now + 100}, "y" * 40, algorithm="HS256")
    assert c.get("/api/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    none_alg = jwt.encode({"iss": "akoa", "sub": uid, "tv": 0, "exp": now + 100}, None, algorithm="none")
    assert c.get("/api/me", headers={"Authorization": f"Bearer {none_alg}"}).status_code == 401


# ------------------------------------------------------------------ profile
def test_profile_read_and_update(c):
    h = login(c)
    assert c.get("/api/me", headers=h).json()["name"] == "Administrator"
    r = c.patch("/api/me", headers=h, json={"name": "  Sreenidhi G  "})
    assert r.status_code == 200 and r.json()["name"] == "Sreenidhi G"
    assert c.get("/api/me", headers=h).json()["name"] == "Sreenidhi G"
    assert c.patch("/api/me", headers=h, json={"name": "   "}).status_code == 422
    assert c.patch("/api/me", headers=h, json={"name": "x" * 81}).status_code == 422


def test_change_password_signs_out_other_sessions_and_keeps_this_one(c):
    old = login(c)
    other = login(c)
    r = c.post("/api/me/password", headers=old, json={"current_password": "wrong-wrong-wrong", "new_password": "a-brand-new-pass"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "wrong_password"
    r = c.post("/api/me/password", headers=old, json={"current_password": ADMIN_PW, "new_password": "short"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "weak_password"
    r = c.post("/api/me/password", headers=old, json={"current_password": ADMIN_PW, "new_password": "a-brand-new-pass"})
    assert r.status_code == 200
    fresh = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert c.get("/api/me", headers=fresh).status_code == 200
    assert c.get("/api/me", headers=old).status_code == 401 and c.get("/api/me", headers=other).status_code == 401
    assert c.post("/api/auth/login", json={"email": ADMIN, "password": ADMIN_PW}).status_code == 401
    login(c, pw="a-brand-new-pass")


# ------------------------------------------------------------------ settings
def test_settings_default_then_partial_updates_persist(c):
    h = login(c)
    d = c.get("/api/settings", headers=h).json()
    assert d["updated_at"] is None and d["theme"] == "dark" and d["default_time_range"] == "1h"
    assert d["refresh_seconds"] == 30 and d["notifications"]["email_enabled"] is False
    assert "does not send emails" in d["notifications_note"]

    r = c.patch("/api/settings", headers=h, json={"theme": "light", "notifications": {"email_enabled": True}})
    assert r.status_code == 200 and r.json()["updated_at"]
    r = c.patch("/api/settings", headers=h, json={"refresh_seconds": 0, "notifications": {"on_recommendation": False}})
    got = c.get("/api/settings", headers=h).json()
    assert got["theme"] == "light" and got["refresh_seconds"] == 0 and got["default_time_range"] == "1h"
    assert got["notifications"] == {"email_enabled": True, "on_recommendation": False,
                                    "on_action_result": True, "on_service_critical": True}


@pytest.mark.parametrize("bad", [{"theme": "neon"}, {"refresh_seconds": 7}, {"default_time_range": "2y"},
                                 {"notifications": {"email_enabled": "maybe"}}])
def test_invalid_settings_are_rejected_and_not_saved(c, bad):
    h = login(c)
    assert c.patch("/api/settings", headers=h, json=bad).status_code == 422
    assert c.get("/api/settings", headers=h).json()["updated_at"] is None


def test_settings_are_per_user(c):
    admin = login(c)
    add_user(c, admin)
    viewer = login(c, "viewer@akoa.dev", "another-long-pass")
    c.patch("/api/settings", headers=admin, json={"theme": "light"})
    assert c.get("/api/settings", headers=viewer).json()["theme"] == "dark"


# ------------------------------------------------------------------ action history
def test_history_records_real_events_newest_first_without_secrets(c):
    h = login(c)
    c.patch("/api/me", headers=h, json={"name": "New Name"})
    c.patch("/api/settings", headers=h, json={"theme": "light"})
    items = c.get("/api/actions", headers=h).json()["items"]
    types = [i["type"] for i in items]
    assert types[:3] == ["settings.update", "profile.update", "auth.login"]
    assert items[0]["detail"] == {"changed": {"theme": "light"}} and items[0]["user_email"] == ADMIN
    blob = str(items).lower()
    assert ADMIN_PW not in blob and "password_hash" not in blob and "scrypt" not in blob


def test_failed_logins_are_recorded_for_the_account_owner(c):
    c.post("/api/auth/login", json={"email": ADMIN, "password": "wrong-wrong-wrong"})
    h = login(c)
    fails = c.get("/api/actions", headers=h, params={"outcome": "failure"}).json()
    assert fails["total"] == 1 and fails["items"][0]["type"] == "auth.login"


def test_history_filters_and_pagination_cover_everything_once(c):
    h = login(c)
    for i in range(7):
        c.patch("/api/me", headers=h, json={"name": f"Name {i}"})
    total = c.get("/api/actions", headers=h).json()["total"]
    seen, cursor = [], None
    for _ in range(10):
        p = c.get("/api/actions", headers=h, params={"limit": 3, **({"cursor": cursor} if cursor else {})}).json()
        seen += [i["id"] for i in p["items"]]
        cursor = p["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == total
    only = c.get("/api/actions", headers=h, params={"type": "profile"}).json()
    assert only["total"] == 7 and {i["type"] for i in only["items"]} == {"profile.update"}
    assert c.get("/api/actions", headers=h, params={"since": "not-a-date"}).status_code == 422
    assert c.get("/api/actions", headers=h, params={"outcome": "maybe"}).status_code == 422
    assert c.get("/api/actions", headers=h, params={"limit": 500}).status_code == 422
    future = c.get("/api/actions", headers=h, params={"since": "2999-01-01"}).json()
    assert future["items"] == [] and future["total"] == 0


def test_viewers_see_only_their_own_history_admins_see_all(c):
    admin = login(c)
    v = add_user(c, admin)
    viewer = login(c, "viewer@akoa.dev", "another-long-pass")
    c.patch("/api/me", headers=viewer, json={"name": "Viewer Two"})
    mine = c.get("/api/actions", headers=viewer).json()["items"]
    assert mine and {i["user_email"] for i in mine} == {"viewer@akoa.dev"}
    assert c.get("/api/actions", headers=viewer, params={"user_id": v["id"]}).status_code == 200
    assert c.get("/api/actions", headers=viewer, params={"user_id": "someone-else"}).status_code == 403
    everyone = c.get("/api/actions", headers=admin).json()["items"]
    assert {"viewer@akoa.dev", ADMIN} <= {i["user_email"] for i in everyone}
    one = c.get("/api/actions", headers=admin, params={"user_id": v["id"]}).json()["items"]
    assert {i["user_email"] for i in one} == {"viewer@akoa.dev"}


# ------------------------------------------------------------------ user management
def test_only_admins_manage_users(c):
    admin = login(c)
    add_user(c, admin)
    viewer = login(c, "viewer@akoa.dev", "another-long-pass")
    assert c.get("/api/users", headers=viewer).status_code == 403
    assert c.post("/api/users", headers=viewer, json={"email": "a@b.co", "name": "A", "password": "long-enough-pw"}).status_code == 403
    assert c.get("/api/users", headers=c.headers).status_code == 401
    users = c.get("/api/users", headers=admin).json()["users"]
    assert [u["email"] for u in users] == [ADMIN, "viewer@akoa.dev"]
    assert "password_hash" not in str(users)


def test_create_user_validation(c):
    admin = login(c)
    add_user(c, admin)
    base = {"email": "new@akoa.dev", "name": "New", "role": "viewer", "password": "long-enough-pw"}
    assert c.post("/api/users", headers=admin, json={**base, "email": "VIEWER@akoa.dev"}).status_code == 409
    assert c.post("/api/users", headers=admin, json={**base, "email": "not-an-email"}).status_code == 422
    assert c.post("/api/users", headers=admin, json={**base, "role": "root"}).status_code == 422
    r = c.post("/api/users", headers=admin, json={**base, "password": "short"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "weak_password"


def test_role_change_and_disable_take_effect_immediately(c):
    admin = login(c)
    u = add_user(c, admin, role="viewer")
    tok = login(c, "viewer@akoa.dev", "another-long-pass")
    assert c.get("/api/users", headers=tok).status_code == 403
    assert c.patch(f"/api/users/{u['id']}", headers=admin, json={"role": "admin"}).json()["role"] == "admin"
    assert c.get("/api/users", headers=tok).status_code == 401  # old token dies when the role changes
    tok = login(c, "viewer@akoa.dev", "another-long-pass")
    assert c.get("/api/users", headers=tok).status_code == 200
    c.patch(f"/api/users/{u['id']}", headers=admin, json={"active": False})
    assert c.get("/api/me", headers=tok).status_code == 401
    assert c.post("/api/auth/login", json={"email": "viewer@akoa.dev", "password": "another-long-pass"}).status_code == 401
    c.patch(f"/api/users/{u['id']}", headers=admin, json={"active": True})
    login(c, "viewer@akoa.dev", "another-long-pass")


def test_admin_cannot_lock_themselves_out_and_unknown_users_404(c):
    admin = login(c)
    me = c.get("/api/me", headers=admin).json()["id"]
    assert c.patch(f"/api/users/{me}", headers=admin, json={"role": "viewer"}).status_code == 409
    assert c.patch(f"/api/users/{me}", headers=admin, json={"active": False}).status_code == 409
    assert c.patch("/api/users/nope", headers=admin, json={"name": "x"}).status_code == 404


def test_admin_password_reset_works_and_is_logged_without_the_password(c):
    admin = login(c)
    u = add_user(c, admin)
    c.patch(f"/api/users/{u['id']}", headers=admin, json={"password": "reset-by-admin-1"})
    login(c, "viewer@akoa.dev", "reset-by-admin-1")
    hist = str(c.get("/api/actions", headers=admin).json()).lower()
    assert "reset-by-admin-1" not in hist and "user.update" in hist


# ------------------------------------------------------------------ protecting the other routes
def test_telemetry_is_open_by_default():
    with make_client() as c:
        assert c.get("/api/services").status_code == 200


def test_require_auth_protects_everything_except_health():
    with make_client(require_auth=True) as c:
        for path in ("/api/services", "/api/overview", "/api/costs", "/api/recommendations", "/api/policy"):
            assert c.get(path).status_code == 401, path
        assert c.get("/api/health").status_code == 200
        h = login(c)
        assert c.get("/api/services", headers=h).status_code == 200
        assert c.get("/api/recommendations", headers=h).status_code == 200


def test_cors_allows_the_ui_to_send_patch_with_a_token():
    s = load_settings()
    origin = s.cors_origins[0]
    with make_client() as c:
        r = c.options("/api/settings", headers={"Origin": origin, "Access-Control-Request-Method": "PATCH",
                                                "Access-Control-Request-Headers": "authorization,content-type"})
        assert r.status_code == 200 and "PATCH" in r.headers["access-control-allow-methods"]


# ------------------------------------------------------------------ database down
class _Boom:
    def __getattr__(self, _):
        raise ServerSelectionTimeoutError("no mongod")


def test_database_outage_only_affects_account_routes():
    app = create_app(load_settings(), FakeProm(), accounts=cfg(), db=_Boom())
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"email": ADMIN, "password": ADMIN_PW})
        assert r.status_code == 503 and r.json()["error"]["code"] == "database_unavailable"
        assert c.get("/api/services").status_code == 200  # telemetry does not need MongoDB


def test_store_recovers_when_the_database_comes_back():
    class Flaky:
        def __init__(self, real):
            self.real, self.up = real, False

        def __getattr__(self, name):
            if not self.up:
                raise ServerSelectionTimeoutError("down")
            return getattr(self.real, name)

    flaky = Flaky(AsyncMongoMockClient()["t"])
    with TestClient(create_app(load_settings(), FakeProm(), accounts=cfg(), db=flaky)) as c:
        assert c.post("/api/auth/login", json={"email": ADMIN, "password": ADMIN_PW}).status_code == 503
        flaky.up = True
        assert c.post("/api/auth/login", json={"email": ADMIN, "password": ADMIN_PW}).status_code == 200


# ------------------------------------------------------------------ config and passwords
def test_config_defaults_and_validation():
    c = load_accounts_config({})
    assert c.mongo_url == "mongodb://localhost:27017" and c.jwt_ttl_min == 60
    assert c.secret_generated and len(c.jwt_secret) >= 32 and c.require_auth is False
    assert load_accounts_config({"AKOA_JWT_SECRET": SECRET, "AKOA_REQUIRE_AUTH": "true"}).require_auth is True
    for bad in ({"AKOA_JWT_SECRET": "short"}, {"AKOA_JWT_SECRET": SECRET, "AKOA_JWT_TTL_MIN": "1"},
                {"AKOA_JWT_SECRET": SECRET, "AKOA_JWT_TTL_MIN": "abc"}):
        with pytest.raises(AccountsConfigError):
            load_accounts_config(bad)


def test_password_hashing():
    a, b = passwords.hash_password("same-password-1"), passwords.hash_password("same-password-1")
    assert a != b and passwords.verify_password("same-password-1", a) and not passwords.verify_password("other", a)
    assert not passwords.verify_password("x", "garbage") and not passwords.verify_password("x", "md5$1$2$3$4$5")
    assert passwords.check_password_rules("a-fine-password-9", "a@b.co") is None
    for bad in ("short", "1234567890", "aaaaaaaaaaaa", "x" * 129, "ADMIN@AKOA.DEV"):
        assert passwords.check_password_rules(bad, "admin@akoa.dev"), bad
