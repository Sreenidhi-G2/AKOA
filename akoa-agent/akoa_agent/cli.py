"""Try the agent from a terminal:  python -m akoa_agent   (asks for your AKOA email + password, never stores them)."""
from __future__ import annotations

import asyncio
import getpass
import os
import sys

import httpx

from .config import AgentConfig
from .runner import AgentRunner


def login(api_url: str, email: str, password: str) -> str:
    r = httpx.post(f"{api_url}/api/auth/login", json={"email": email, "password": password}, timeout=15)
    if r.status_code != 200:
        raise SystemExit(f"Login failed ({r.status_code}). Check email/password and that the backend is running at {api_url}.")
    body = r.json()
    token = body.get("access_token") or body.get("token")
    if not token:
        raise SystemExit("Login response had no access token.")
    return token


async def repl(runner: AgentRunner, token: str) -> None:
    history: list[tuple[str, str]] = []
    print(f"AKOA agent ({runner.cfg.model}, read-only). Ask about services, costs, recommendations. Ctrl+C or 'exit' to quit.\n")
    while True:
        try:
            q = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if q.lower() in ("exit", "quit"):
            return
        async for ev in runner.stream(token, q, history):
            t = ev["type"]
            if t == "tool_call":
                print(f"  · {ev['name']} {ev['args'] or ''}")
            elif t == "tool_result":
                print(f"    {'ok' if ev['ok'] else 'FAILED'} {ev['ms']}ms{' – ' + ev['note'] if ev['note'] else ''}")
            elif t == "retry":
                print(f"  · re-checking, not in tool data: {', '.join(ev['unsupported'])}")
            elif t == "final":
                print(f"\nakoa> {ev['answer']}\n  [{'verified' if ev['verified'] else 'NOT VERIFIED'} · {ev['llm_calls']} model calls · {ev['duration_ms']}ms]\n")
                if ev["error"] is None or ev["error"] == "rejected":
                    history += [("user", q), ("assistant", ev["answer"])]


def main() -> None:
    cfg = AgentConfig.from_env(os.environ)
    token = os.environ.get("AKOA_AGENT_TOKEN")
    if not token:
        email = input("AKOA email: ").strip()
        token = login(cfg.api_url, email, getpass.getpass("Password: "))
    try:
        asyncio.run(repl(AgentRunner(cfg), token))
    except KeyboardInterrupt:
        sys.exit(0)
