"""The agent graph:  guard -> agent <-> tools -> verify -> (retry once) -> end

- guard   rejects empty / oversized questions before any model call
- agent   the model, with tools bound until the budgets run out
- tools   runs the model's tool calls: allowlist, budget, timeout, repeat-cache, size cap
- verify  every number and id in the answer must appear in this run's tool results (or the user's own text)
"""
from __future__ import annotations

import asyncio
import json
import operator
import re
import time
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from . import verify as V
from .config import AgentConfig
from .prompts import BUDGET_NOTE, RETRY_TEMPLATE, SYSTEM_PROMPT, UNVERIFIED_FOOTER

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class State(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    tool_calls: int
    llm_calls: int
    retries: int
    tool_log: Annotated[list[dict[str, Any]], operator.add]
    unsupported: list[str]
    verified: bool
    answer: str
    error: str | None
    retry: bool


def clean_question(text: str) -> str:
    return _CONTROL.sub(" ", text).strip()


def text_of(content: Any) -> str:
    """Tool and model content can be a string or a list of blocks; flatten to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                parts.append(str(b.get("text", "")))
        return "".join(parts)
    return str(content)


def build_graph(llm: Any, tools: list[Any], cfg: AgentConfig):
    by_name = {t.name: t for t in tools}
    llm_tools = llm.bind_tools(tools) if tools else llm

    # ---------------------------------------------------------------- guard
    async def guard(state: State) -> dict[str, Any]:
        last = state["messages"][-1]
        q = clean_question(text_of(last.content)) if isinstance(last, HumanMessage) else ""
        if not q:
            return {"error": "Ask a question about your cluster.", "answer": "Ask a question about your cluster.", "verified": True}
        if len(q) > cfg.max_question_chars:
            msg = f"That question is too long ({len(q)} characters; the limit is {cfg.max_question_chars})."
            return {"error": msg, "answer": msg, "verified": True}
        return {}

    def after_guard(state: State) -> str:
        return END if state.get("error") else "agent"

    # ---------------------------------------------------------------- agent
    def budget_spent(state: State) -> bool:
        return state.get("tool_calls", 0) >= cfg.max_tool_calls or state.get("llm_calls", 0) >= cfg.max_llm_calls - 1

    async def agent(state: State) -> dict[str, Any]:
        spent = budget_spent(state) or not tools
        msgs: list[AnyMessage] = [SystemMessage(SYSTEM_PROMPT), *state["messages"]]
        if spent:
            msgs.append(SystemMessage(BUDGET_NOTE))
        resp = await (llm if spent else llm_tools).ainvoke(msgs)
        if spent and getattr(resp, "tool_calls", None):
            resp = AIMessage(content=text_of(resp.content))  # the model ignored "no tools": drop the calls
        return {"messages": [resp], "llm_calls": state.get("llm_calls", 0) + 1}

    def after_agent(state: State) -> str:
        last = state["messages"][-1]
        return "tools" if getattr(last, "tool_calls", None) else "verify"

    # ---------------------------------------------------------------- tools
    async def run_tools(state: State) -> dict[str, Any]:
        last = state["messages"][-1]
        used = state.get("tool_calls", 0)
        seen: dict[str, str] = {}
        for m in state["messages"]:
            if isinstance(m, ToolMessage) and m.additional_kwargs.get("call_key"):
                seen[m.additional_kwargs["call_key"]] = text_of(m.content)
        out_msgs: list[ToolMessage] = []
        log: list[dict[str, Any]] = []
        for call in last.tool_calls:
            name, args, cid = call["name"], call.get("args") or {}, call["id"]
            key = name + json.dumps(args, sort_keys=True, default=str)
            started = time.perf_counter()
            entry = {"name": name, "args": args, "ok": False, "ms": 0, "note": None}

            def reply(content: str, **extra: Any) -> ToolMessage:
                return ToolMessage(content=content, tool_call_id=cid, name=name, additional_kwargs={"call_key": key, **extra})

            if name not in by_name:
                entry["note"] = "not an available tool"
                out_msgs.append(reply(f"Error: '{name}' is not an available tool. Available tools: {', '.join(sorted(by_name))}."))
            elif key in seen:
                entry.update(ok=True, note="repeat, served from this run's earlier result")
                out_msgs.append(reply(seen[key]))
            elif used >= cfg.max_tool_calls:
                entry["note"] = "tool budget exhausted"
                out_msgs.append(reply("Error: the tool budget for this question is used up. Answer with what you have."))
            else:
                used += 1
                try:
                    raw = await asyncio.wait_for(by_name[name].ainvoke(args), timeout=cfg.tool_timeout_s)
                    content = text_of(raw[0] if isinstance(raw, tuple) else raw)
                    entry["ok"] = not content.startswith("Error")  # MCP isError results arrive as "Error executing tool …"
                    if not entry["ok"]:
                        entry["note"] = "tool error"
                except asyncio.TimeoutError:
                    content = f"Error: {name} timed out after {cfg.tool_timeout_s:g}s."
                    entry["note"] = "timeout"
                except Exception as exc:  # tool/validation/backend errors are information for the model, not crashes
                    content = f"Error: {_short(exc)}"
                    entry["note"] = "error"
                if len(content) > cfg.tool_result_chars:
                    content = content[: cfg.tool_result_chars] + "\n…[result truncated]"
                seen[key] = content
                out_msgs.append(reply(content))
            entry["ms"] = int((time.perf_counter() - started) * 1000)
            log.append(entry)
        return {"messages": out_msgs, "tool_calls": used, "tool_log": log}

    # --------------------------------------------------------------- verify
    async def verify(state: State) -> dict[str, Any]:
        last = state["messages"][-1]
        answer = V.strip_thinking(text_of(last.content)) if isinstance(last, AIMessage) else ""
        if not answer:
            return {"answer": "I could not produce an answer. Please try again.", "verified": False, "unsupported": [], "retry": False}
        sources = [text_of(m.content) for m in state["messages"] if isinstance(m, (ToolMessage, HumanMessage))
                   and not (isinstance(m, HumanMessage) and m.additional_kwargs.get("verification_feedback"))]
        res = V.check(answer, sources)
        if res.ok:
            return {"answer": answer, "verified": True, "unsupported": [], "retry": False}
        if state.get("retries", 0) < 1 and state.get("llm_calls", 0) < cfg.max_llm_calls:
            fb = HumanMessage(RETRY_TEMPLATE.format(items=", ".join(res.items)), additional_kwargs={"verification_feedback": True})
            return {"messages": [fb], "retries": state.get("retries", 0) + 1, "retry": True, "unsupported": res.items}
        return {
            "answer": answer + UNVERIFIED_FOOTER.format(items=", ".join(res.items)),
            "verified": False,
            "unsupported": res.items,
            "retry": False,
        }

    def after_verify(state: State) -> str:
        return "agent" if state.get("retry") else END

    g = StateGraph(State)
    g.add_node("guard", guard)
    g.add_node("agent", agent)
    g.add_node("tools", run_tools)
    g.add_node("verify", verify)
    g.add_edge(START, "guard")
    g.add_conditional_edges("guard", after_guard, {"agent": "agent", END: END})
    g.add_conditional_edges("agent", after_agent, {"tools": "tools", "verify": "verify"})
    g.add_edge("tools", "agent")
    g.add_conditional_edges("verify", after_verify, {"agent": "agent", END: END})
    return g.compile()


def _short(exc: Exception, limit: int = 400) -> str:
    s = " ".join(str(exc).split()) or exc.__class__.__name__
    return s if len(s) <= limit else s[: limit - 1] + "…"
