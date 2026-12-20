"""Scripted model + helpers so graph logic is tested without a real LLM."""
import asyncio
from typing import Any, Callable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult


def say(text: str) -> AIMessage:
    return AIMessage(content=text)


def call(name: str, args: dict | None = None, cid: str | None = None) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args or {}, "id": cid or f"c-{name}", "type": "tool_call"}])


class ScriptedLLM(BaseChatModel):
    """Replies from a script. An item may be a message or a function(messages, tools_bound) -> message."""

    script: list[Any]
    seen: list[dict] = []
    tools_bound: bool = False
    delay: float = 0.0
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        clone = self.model_copy(update={"tools_bound": True})
        clone.seen = self.seen  # share the log
        return clone

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        raise NotImplementedError

    async def _agenerate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kw):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.seen.append({"messages": list(messages), "tools_bound": self.tools_bound})
        n = len(self.seen) - 1
        item = self.script[min(n, len(self.script) - 1)]
        msg = item(messages, self.tools_bound) if callable(item) else item
        return ChatResult(generations=[ChatGeneration(message=msg)])


def scripted(*items, delay: float = 0.0) -> ScriptedLLM:
    return ScriptedLLM(script=list(items), seen=[], delay=delay)
