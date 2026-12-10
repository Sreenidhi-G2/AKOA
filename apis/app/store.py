"""MongoDB access for users, per-user settings and the action history (audit log).

Written against the subset of the async collection API that both PyMongo's AsyncMongoClient and
the mongomock-motor test double provide. The client is created lazily on first use, so importing
or creating the app never touches the network, and the telemetry endpoints work without MongoDB.
"""
import logging
import re
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo.errors import DuplicateKeyError, PyMongoError

from . import passwords
from .accounts_config import AccountsConfig
from .errors import ApiError

log = logging.getLogger("akoa.accounts")


def now() -> str:
    """UTC, fixed-width ISO format, so plain string comparison orders correctly."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex


def db_unavailable() -> ApiError:
    return ApiError(503, "database_unavailable", "AKOA cannot reach its database (MongoDB). Telemetry pages still work.")


class Store:
    def __init__(self, cfg: AccountsConfig, db=None):
        self.cfg = cfg
        self._db = db
        self._ready = False

    async def ready(self) -> None:
        """Connect, create indexes, seed the first admin. Retried on each request until it works."""
        if self._ready:
            return
        try:
            if self._db is None:
                from pymongo import AsyncMongoClient

                client = AsyncMongoClient(self.cfg.mongo_url, serverSelectionTimeoutMS=3000)
                self._db = client[self.cfg.mongo_db]
            await self._db.users.create_index("email", unique=True)
            await self._db.settings.create_index("user_id", unique=True)
            await self._db.actions.create_index([("ts", -1), ("_id", -1)])
            await self._db.actions.create_index([("user_id", 1), ("ts", -1)])
            await self._seed_admin()
        except PyMongoError as e:
            log.error("MongoDB not available: %s", e)
            raise db_unavailable() from None
        self._ready = True

    async def _seed_admin(self) -> None:
        c = self.cfg
        if not (c.admin_email and c.admin_password) or await self._db.users.count_documents({}) > 0:
            return
        problem = passwords.check_password_rules(c.admin_password, c.admin_email)
        if problem:
            log.error("AKOA_ADMIN_PASSWORD rejected, no admin created: %s", problem)
            return
        user = await self.create_user(c.admin_email, "Administrator", "admin", c.admin_password)
        await self.record("user.create", "success", f"First admin account created for {user['email']}",
                          target=user["_id"], detail={"seeded": True})
        log.info("Created first admin %s", c.admin_email)

    # ------------------------------------------------------------ users
    async def create_user(self, email: str, name: str, role: str, password: str) -> dict:
        ts = now()
        doc = {
            "_id": new_id(), "email": email, "name": name, "role": role,
            "password_hash": passwords.hash_password(password), "active": True,
            "token_version": 0, "failed_logins": 0, "locked_until": None,
            "created_at": ts, "updated_at": ts, "last_login_at": None,
        }
        try:
            await self._db.users.insert_one(doc)
            print(f"Created user {email} with role {role} and id {doc['_id']}")
        except DuplicateKeyError:
            raise ApiError(409, "email_in_use", "A user with this email already exists.") from None
        return doc

    async def get_user(self, user_id: str) -> dict | None:
        return await self._db.users.find_one({"_id": user_id})

    async def get_user_by_email(self, email: str) -> dict | None:
        return await self._db.users.find_one({"email": email})

    async def update_user(self, user_id: str, fields: dict, bump_token: bool = False) -> None:
        op: dict = {"$set": {**fields, "updated_at": now()}}
        if bump_token:
            op["$inc"] = {"token_version": 1}  # invalidates every token issued before this change
        await self._db.users.update_one({"_id": user_id}, op)

    async def register_failed_login(self, user: dict, max_attempts: int, lock_minutes: int) -> str | None:
        """Returns the lock-until time if this failure locked the account."""
        fails = user.get("failed_logins", 0) + 1
        locked = None
        fields: dict = {"failed_logins": fails}
        if fails >= max_attempts:
            locked = datetime.fromtimestamp(
                datetime.now(timezone.utc).timestamp() + lock_minutes * 60, timezone.utc
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            fields.update(locked_until=locked, failed_logins=0)
        await self._db.users.update_one({"_id": user["_id"]}, {"$set": fields})
        return locked

    async def list_users(self) -> list[dict]:
        return await self._db.users.find({}).sort([("created_at", 1)]).to_list(length=1000)

    async def count_active_admins(self) -> int:
        return await self._db.users.count_documents({"role": "admin", "active": True})

    # ------------------------------------------------------------ settings
    async def get_settings(self, user_id: str) -> dict | None:
        return await self._db.settings.find_one({"user_id": user_id})

    async def save_settings(self, user_id: str, values: dict) -> str:
        ts = now()
        await self._db.settings.update_one(
            {"user_id": user_id}, {"$set": {**values, "user_id": user_id, "updated_at": ts}}, upsert=True
        )
        return ts

    # ------------------------------------------------------------ action history
    async def record(self, type_: str, outcome: str, summary: str, user: dict | None = None,
                     target: str | None = None, detail: dict | None = None,
                     ip: str | None = None, email: str | None = None) -> None:
        """Append one entry. Never pass secrets in `detail`. Failures here must not break the request."""
        doc = {
            "_id": new_id(), "ts": now(), "type": type_, "outcome": outcome, "summary": summary,
            "user_id": user["_id"] if user else None,
            "user_email": user["email"] if user else email,
            "user_role": user["role"] if user else None,
            "target": target, "detail": detail or {}, "ip": ip,
        }
        try:
            await self._db.actions.insert_one(doc)
        except PyMongoError:
            log.exception("Could not write action history entry %s", type_)

    async def list_actions(self, *, user_id: str | None, type_prefix: str | None, outcome: str | None,
                           since: str | None, cursor: str | None, limit: int) -> tuple[list[dict], int]:
        flt: dict = {}
        if user_id:
            flt["user_id"] = user_id
        if type_prefix:
            flt["type"] = {"$regex": "^" + re.escape(type_prefix)}
        if outcome:
            flt["outcome"] = outcome
        if since:
            flt["ts"] = {"$gte": since}
        total = await self._db.actions.count_documents(flt)
        page = dict(flt)
        if cursor:
            ts, _, last_id = cursor.partition("|")
            older = {"$or": [{"ts": {"$lt": ts}}, {"ts": ts, "_id": {"$lt": last_id}}]}
            page = {"$and": [flt, older]} if flt else older
        rows = await self._db.actions.find(page).sort([("ts", -1), ("_id", -1)]).limit(limit).to_list(length=limit)
        return rows, total


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(PyMongoError)
    async def _mongo_down(_: Request, __: PyMongoError):
        e = db_unavailable()
        return JSONResponse(status_code=e.status, content={"error": {"code": e.code, "message": e.message}})
