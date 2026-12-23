"""HTTP API for the Copilot page.   python -m akoa_agent.api   (default http://127.0.0.1:8200)

- Identity: the caller's own AKOA token. It is checked by asking the AKOA backend (GET /api/me), so the
  backend stays the only authority on who is signed in. The same token is then used for every tool call.
- Threads and messages live in MongoDB (same server as the backend, collection `agent_threads`), private to
  their owner: other users, admins included, get a 404.
- An answer is streamed as Server-Sent Events: user_message, tool_call, tool_result, retry, final.
  There is no token streaming on purpose: the verifier must see the whole answer before it is shown.
- The token is never stored, logged, or put in an event.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from pymongo.errors import PyMongoError

from .config import AgentConfig
from .graph import clean_question
from .runner import AgentRunner

log = logging.getLogger("akoa.agent.api")
THREAD_ID = re.compile(r"^[0-9a-f]{32}$")
ERROR_NO_HISTORY = {"timeout", "cancelled"}  # answers that were never produced are not replayed to the model


@dataclass(frozen=True)
class ApiConfig:
    host: str = "127.0.0.1"
    port: int = 8200
    cors_origins: tuple[str, ...] = (
        "http://localhost:8080", "http://127.0.0.1:8080", "http://localhost:5173", "http://127.0.0.1:5173",
        "http://localhost:3000", "http://127.0.0.1:3000",
    )
    mongo_url: str = "mongodb://localhost:27017"
    mongo_db: str = "akoa"
    max_concurrent: int = 2  # model runs at once; a laptop GPU/CPU cannot do more
    max_thread_messages: int = 100
    max_threads_listed: int = 50

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "ApiConfig":
        e = os.environ if env is None else env
        d = ApiConfig()

        def num(key: str, default: int) -> int:
            raw = e.get(key)
            if raw in (None, ""):
                return default
            try:
                v = int(raw)
            except ValueError:
                raise SystemExit(f"{key} must be a whole number, got {raw!r}") from None
            if v <= 0:
                raise SystemExit(f"{key} must be positive, got {raw!r}")
            return v

        origins = tuple(o.strip().rstrip("/") for o in (e.get("AKOA_AGENT_CORS_ORIGINS") or "").split(",") if o.strip())
        return ApiConfig(
            host=e.get("AKOA_AGENT_HOST") or d.host,
            port=num("AKOA_AGENT_PORT", d.port),
            cors_origins=origins or d.cors_origins,
            mongo_url=e.get("AKOA_MONGO_URL") or d.mongo_url,
            mongo_db=e.get("AKOA_MONGO_DB") or d.mongo_db,
            max_concurrent=num("AKOA_AGENT_MAX_CONCURRENT", d.max_concurrent),
            max_thread_messages=num("AKOA_AGENT_MAX_THREAD_MESSAGES", d.max_thread_messages),
        )


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


class NewMessage(BaseModel):
    content: str


class NewThread(BaseModel):
    title: str | None = None


def compact_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools[:20]:
        args = json.dumps(t.get("args") or {}, default=str)
        out.append({"name": t.get("name"), "ok": bool(t.get("ok")), "ms": t.get("ms"), "note": t.get("note"),
                    "args": args[:200]})
    return out


def create_app(cfg: AgentConfig | None = None, api: ApiConfig | None = None, *, db: Any = None,
               llm: Any = None, tool_provider: Any = None) -> FastAPI:
    cfg = cfg or AgentConfig.from_env()
    api = api or ApiConfig.from_env()
    runner = AgentRunner(cfg, llm=llm, tool_provider=tool_provider)
    state: dict[str, Any] = {"db": db, "busy": set(), "sem": None, "ollama": (0.0, None)}

    def threads():
        if state["db"] is None:
            from pymongo import AsyncMongoClient

            client = AsyncMongoClient(api.mongo_url, serverSelectionTimeoutMS=3000)
            state["db"] = client[api.mongo_db]
        return state["db"].agent_threads

    async def ensure_indexes() -> None:
        if not state.get("indexed"):
            await threads().create_index([("owner", 1), ("updated_at", -1)])
            state["indexed"] = True

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield

    app = FastAPI(title="AKOA agent API", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=list(api.cors_origins), allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type"])

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        return JSONResponse({"error": {"code": "invalid_request", "message": "The request body is not valid."}}, status_code=422)

    @app.exception_handler(PyMongoError)
    async def _mongo(_: Request, exc: PyMongoError):
        log.error("MongoDB error: %s", type(exc).__name__)
        return JSONResponse({"error": {"code": "database_unavailable",
                                       "message": "The agent cannot reach its database (MongoDB)."}}, status_code=503)

    # ------------------------------------------------------------------ identity
    async def current_user(request: Request) -> dict[str, Any]:
        header = request.headers.get("authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise ApiError(401, "unauthorized", "Sign in to use the Copilot.")
        token = token.strip()
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"{cfg.api_url}/api/me", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            raise ApiError(502, "backend_unreachable", f"The AKOA backend is not reachable at {cfg.api_url}.") from None
        if r.status_code in (401, 403):
            raise ApiError(401, "unauthorized", "Your session is not valid. Please sign in again.")
        if r.status_code != 200:
            raise ApiError(502, "backend_error", "The AKOA backend could not verify your session.")
        me = r.json()
        if not me.get("id") or me.get("active") is False:
            raise ApiError(401, "unauthorized", "Your session is not valid. Please sign in again.")
        return {"id": me["id"], "email": me.get("email"), "role": me.get("role"), "token": token}

    async def owned(thread_id: str, user: dict[str, Any], *, with_messages: bool = True) -> dict[str, Any]:
        if not THREAD_ID.match(thread_id):
            raise ApiError(404, "thread_not_found", "That conversation does not exist.")
        await ensure_indexes()
        doc = await threads().find_one({"_id": thread_id, "owner": user["id"]}, None if with_messages else {"messages": 0})
        if not doc:
            raise ApiError(404, "thread_not_found", "That conversation does not exist.")
        return doc

    def summary(doc: dict[str, Any]) -> dict[str, Any]:
        return {"id": doc["_id"], "title": doc.get("title") or "New conversation", "created_at": doc["created_at"],
                "updated_at": doc["updated_at"], "message_count": doc.get("message_count", 0)}

    # ------------------------------------------------------------------ routes
    @app.get("/api/agent/health")
    async def health() -> dict[str, Any]:
        at, cached = state["ollama"]
        if time.monotonic() - at > 10:
            up, has_model = False, False
            try:
                async with httpx.AsyncClient(timeout=2) as client:
                    r = await client.get(f"{cfg.ollama_url}/api/tags")
                up = r.status_code == 200
                if up:
                    names = [m.get("name", "") for m in (r.json().get("models") or [])]
                    has_model = any(n == cfg.model or n.split(":")[0] == cfg.model for n in names) if ":" not in cfg.model \
                        else cfg.model in names
            except (httpx.HTTPError, ValueError):
                pass
            cached = {"ollama": up, "model_available": has_model}
            state["ollama"] = (time.monotonic(), cached)
        return {"status": "ok", "model": cfg.model, "mode": "read-only", "tiers": list(cfg.allowed_tiers), **cached}

    @app.get("/api/agent/threads")
    async def list_threads(request: Request) -> dict[str, Any]:
        user = await current_user(request)
        await ensure_indexes()
        cursor = threads().find({"owner": user["id"]}, {"messages": 0}).sort("updated_at", -1).limit(api.max_threads_listed)
        return {"threads": [summary(d) async for d in cursor]}

    @app.post("/api/agent/threads", status_code=201)
    async def create_thread(request: Request, body: NewThread | None = None) -> dict[str, Any]:
        user = await current_user(request)
        await ensure_indexes()
        title = clean_question(body.title or "")[:80] if body and body.title else ""
        doc = {"_id": new_id(), "owner": user["id"], "title": title, "created_at": now(), "updated_at": now(),
               "message_count": 0, "messages": []}
        await threads().insert_one(doc)
        return summary(doc)

    @app.get("/api/agent/threads/{thread_id}")
    async def get_thread(thread_id: str, request: Request) -> dict[str, Any]:
        user = await current_user(request)
        doc = await owned(thread_id, user)
        return {**summary(doc), "messages": doc.get("messages", [])}

    @app.delete("/api/agent/threads/{thread_id}", status_code=204)
    async def delete_thread(thread_id: str, request: Request):
        user = await current_user(request)
        await owned(thread_id, user, with_messages=False)
        if thread_id in state["busy"]:
            raise ApiError(409, "thread_busy", "That conversation is answering right now. Stop it first.")
        await threads().delete_one({"_id": thread_id, "owner": user["id"]})
        return JSONResponse(status_code=204, content=None)

    @app.post("/api/agent/threads/{thread_id}/messages")
    async def send_message(thread_id: str, body: NewMessage, request: Request):
        user = await current_user(request)
        doc = await owned(thread_id, user)
        text = clean_question(body.content)
        if not text:
            raise ApiError(422, "empty_message", "Type a question first.")
        if len(text) > cfg.max_question_chars:
            raise ApiError(422, "message_too_long", f"That question is too long (limit {cfg.max_question_chars} characters).")
        past = doc.get("messages", [])
        if len(past) + 2 > api.max_thread_messages:
            raise ApiError(409, "thread_full", "This conversation is full. Start a new one.")
        if thread_id in state["busy"]:
            raise ApiError(409, "thread_busy", "This conversation is already answering a question.")
        state["busy"].add(thread_id)
        history = [(m["role"], m["content"]) for m in past if not (m["role"] == "assistant" and m.get("error") in ERROR_NO_HISTORY)]
        if state["sem"] is None:
            state["sem"] = asyncio.Semaphore(api.max_concurrent)
        sem: asyncio.Semaphore = state["sem"]
        started = time.perf_counter()

        async def push(msg: dict[str, Any], *, title: str | None = None) -> None:
            update: dict[str, Any] = {"$push": {"messages": msg}, "$inc": {"message_count": 1}, "$set": {"updated_at": now()}}
            if title:
                update["$set"]["title"] = title
            await threads().update_one({"_id": thread_id, "owner": user["id"]}, update)

        async def stream() -> AsyncIterator[str]:
            saved = False
            try:
                user_msg = {"id": new_id(), "role": "user", "content": text, "at": now()}
                await push(user_msg, title=None if doc.get("title") else text[:60])
                yield sse("user_message", {"message": user_msg})
                if sem.locked():
                    yield sse("queued", {})
                async with sem:
                    async for ev in runner.stream(user["token"], text, history):
                        if ev["type"] != "final":
                            yield sse(ev["type"], ev)
                            continue
                        msg = {"id": new_id(), "role": "assistant", "content": ev["answer"], "at": now(),
                               "verified": ev["verified"], "unsupported": ev["unsupported"], "tools": compact_tools(ev["tools"]),
                               "llm_calls": ev["llm_calls"], "duration_ms": ev["duration_ms"], "error": ev["error"]}
                        await push(msg)
                        saved = True
                        yield sse("final", {"message": msg})
            finally:
                try:
                    if not saved:  # the browser went away or something broke: never leave a question without an answer
                        stub = {"id": new_id(), "role": "assistant", "content": "Stopped before an answer was produced.", "at": now(),
                                "verified": False, "unsupported": [], "tools": [], "llm_calls": 0,
                                "duration_ms": int((time.perf_counter() - started) * 1000), "error": "cancelled"}
                        await asyncio.shield(push(stub))
                except BaseException:  # noqa: BLE001 - best effort, the lock below must be released
                    log.warning("could not record the stopped answer")
                finally:
                    state["busy"].discard(thread_id)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg, api = AgentConfig.from_env(), ApiConfig.from_env()
    log.info("AKOA agent API on http://%s:%s · backend %s · model %s · MongoDB %s/%s", api.host, api.port, cfg.api_url,
             cfg.model, api.mongo_url.split("@")[-1], api.mongo_db)
    uvicorn.run(create_app(cfg, api), host=api.host, port=api.port, log_level="warning")


if __name__ == "__main__":
    main()
