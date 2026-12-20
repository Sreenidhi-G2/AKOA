"""Runs one question through the graph, as one user, and reports what happened as events."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, AsyncIterator, Sequence

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from .config import AgentConfig
from .graph import build_graph, clean_question, text_of
from .tools import McpToolProvider, ToolProvider

MAX_HISTORY_CHARS = 2000


@dataclass
class RunResult:
    run_id: str
    answer: str
    verified: bool
    unsupported: list[str] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    llm_calls: int = 0
    duration_ms: int = 0
    error: str | None = None

    def as_event(self) -> dict[str, Any]:
        return {"type": "final", **asdict(self)}


def trim_history(history: Sequence[tuple[str, str]], turns: int) -> list[AnyMessage]:
    """Only the plain question/answer text of the last few turns. Old tool output is never replayed:
    each answer is built from fresh tool calls, so nothing stale can leak into it."""
    keep = list(history)[-turns * 2:]
    out: list[AnyMessage] = []
    for role, content in keep:
        content = clean_question(content)[:MAX_HISTORY_CHARS]
        if not content:
            continue
        out.append(HumanMessage(content) if role == "user" else AIMessage(content))
    return out


class AgentRunner:
    def __init__(self, cfg: AgentConfig, llm: Any | None = None, tool_provider: ToolProvider | None = None):
        self.cfg = cfg
        self._llm = llm
        self.tools = tool_provider or McpToolProvider(cfg)

    def _model(self) -> Any:
        if self._llm is None:
            from .llm import make_llm

            self._llm = make_llm(self.cfg)
        return self._llm

    async def run(self, token: str | None, question: str, history: Sequence[tuple[str, str]] = ()) -> RunResult:
        final: dict[str, Any] = {}
        async for ev in self.stream(token, question, history):
            if ev["type"] == "final":
                final = ev
        return RunResult(**{k: v for k, v in final.items() if k != "type"})

    async def stream(self, token: str | None, question: str, history: Sequence[tuple[str, str]] = ()) -> AsyncIterator[dict[str, Any]]:
        cfg = self.cfg
        run_id = uuid.uuid4().hex
        started = time.perf_counter()
        tools_log: list[dict[str, Any]] = []
        acc: dict[str, Any] = {"answer": "", "verified": False, "unsupported": [], "llm_calls": 0, "error": None}

        def final() -> dict[str, Any]:
            return RunResult(
                run_id=run_id, answer=acc["answer"], verified=acc["verified"], unsupported=acc["unsupported"],
                tools=tools_log, llm_calls=acc["llm_calls"], duration_ms=int((time.perf_counter() - started) * 1000),
                error=acc["error"],
            ).as_event()

        deadline = started + cfg.run_timeout_s
        messages = [*trim_history(history, cfg.history_turns), HumanMessage(question)]
        try:
            async with self.tools.open(token) as tools:
                graph = build_graph(self._model(), tools, cfg)
                it = graph.astream({"messages": messages, "tool_calls": 0, "llm_calls": 0, "retries": 0}, stream_mode="updates").__aiter__()
                try:
                    while True:
                        remaining = deadline - time.perf_counter()
                        if remaining <= 0:
                            raise asyncio.TimeoutError
                        try:
                            update = await asyncio.wait_for(it.__anext__(), timeout=remaining)
                        except StopAsyncIteration:
                            break
                        for ev in self._events(update, acc, tools_log):
                            yield ev
                finally:
                    aclose = getattr(it, "aclose", None)
                    if aclose:
                        await aclose()
        except BaseException as raw:
            if isinstance(raw, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                raise
            exc = _leaf(raw)  # anyio task groups (MCP sessions) wrap the real error in an ExceptionGroup
            if isinstance(exc, asyncio.TimeoutError):
                acc.update(error="timeout", answer=f"That took longer than {cfg.run_timeout_s:g}s, so I stopped. Try a narrower question.", verified=False)
            else:
                acc.update(error=type(exc).__name__, answer=_friendly(exc, cfg), verified=False)
        yield final()

    def _events(self, update: dict[str, Any], acc: dict[str, Any], tools_log: list[dict[str, Any]]) -> list[dict[str, Any]]:
        evs: list[dict[str, Any]] = []
        for node, upd in update.items():
            upd = upd or {}
            if node == "agent":
                acc["llm_calls"] = upd.get("llm_calls", acc["llm_calls"])
                for call in getattr(upd["messages"][-1], "tool_calls", None) or []:
                    evs.append({"type": "tool_call", "name": call["name"], "args": call.get("args") or {}})
            elif node == "tools":
                for entry in upd.get("tool_log", []):
                    tools_log.append(entry)
                    evs.append({"type": "tool_result", "name": entry["name"], "ok": entry["ok"], "ms": entry["ms"], "note": entry["note"]})
            elif node == "verify" and upd.get("retry"):
                evs.append({"type": "retry", "unsupported": upd.get("unsupported", [])})
            if node in ("verify", "guard") and not upd.get("retry") and "answer" in upd:
                acc.update(answer=upd["answer"], verified=upd.get("verified", False), unsupported=upd.get("unsupported", []))
                if upd.get("error"):
                    acc["error"] = "rejected"
        return evs


def _leaf(exc: BaseException) -> BaseException:
    while True:
        subs = getattr(exc, "exceptions", None)
        if not subs:
            return exc
        exc = subs[0]


def _friendly(exc: Exception, cfg: AgentConfig) -> str:
    name = type(exc).__name__
    text = str(exc).lower()
    if "11434" in text or "ollama" in text or name in ("ConnectError", "ResponseError"):
        return f"I could not reach the language model ({cfg.model} at {cfg.ollama_url}). Is Ollama running and the model pulled?"
    if "401" in text or "unauthorized" in text:
        return "Your session is not valid for the AKOA backend. Please sign in again."
    return "Something went wrong while answering. Nothing was changed; please try again."
