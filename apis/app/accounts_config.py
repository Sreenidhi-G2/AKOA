"""Accounts/database settings from environment variables. Validated at startup."""
import logging
import os
import secrets
from dataclasses import dataclass

log = logging.getLogger("akoa.accounts")


class AccountsConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AccountsConfig:
    mongo_url: str
    mongo_db: str
    jwt_secret: str
    jwt_ttl_min: int
    admin_email: str | None  # first-run admin, created only when the users collection is empty
    admin_password: str | None
    require_auth: bool  # True = every /api route except /api/health needs a login
    secret_generated: bool  # True = no AKOA_JWT_SECRET set; tokens die when the API restarts


def _flag(v: str | None, default: bool = False) -> bool:
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def load_accounts_config(env: dict | None = None) -> AccountsConfig:
    env = os.environ if env is None else env
    secret = env.get("AKOA_JWT_SECRET")
  
    generated = not secret
    if generated:
        secret = secrets.token_urlsafe(48)
        log.warning("AKOA_JWT_SECRET is not set: using a random secret, so logins end whenever the API restarts.")
    elif len(secret) < 32:
        raise AccountsConfigError("AKOA_JWT_SECRET must be at least 32 characters.")
    try:
        ttl = int(env.get("AKOA_JWT_TTL_MIN", "60"))
    except ValueError:
        raise AccountsConfigError("AKOA_JWT_TTL_MIN must be a whole number of minutes.") from None
    if not 5 <= ttl <= 10080:
        raise AccountsConfigError("AKOA_JWT_TTL_MIN must be between 5 and 10080.")
    email = (env.get("AKOA_ADMIN_EMAIL") or "").strip().lower() or None
    return AccountsConfig(
        mongo_url=env.get("AKOA_MONGO_URL", "mongodb://localhost:27017"),
        mongo_db=env.get("AKOA_MONGO_DB", "akoa"),
        jwt_secret=secret,
        jwt_ttl_min=ttl,
        admin_email=email,
        admin_password=env.get("AKOA_ADMIN_PASSWORD") or None,
        require_auth=_flag(env.get("AKOA_REQUIRE_AUTH")),
        secret_generated=generated,
    )
