"""The Copilot HTTP API against a real server: real AKOA backend (identity), real MCP tools, mongomock for
threads, scripted model. Sync tests with real HTTP so streaming and disconnects behave like the browser's."""
import json
import time
from contextlib import contextmanager

import httpx
import pytest

from akoa_agent.api import ApiConfig, create_app
from akoa_agent.config import AgentConfig
from conftest import MCP_DIR, Running, free_port
from testkit import call, say, scripted

ORIGIN = "http://localhost:5173"


@contextmanager
def agent(backend, llm, *, db=None, cfg_over=None, **api_over):
    from mongomock_motor import AsyncMongoMockClient

    cfg = AgentConfig(api_url=backend.url, mcp_dir=str(MCP_DIR), **(cfg_over or {}))
    api = ApiConfig(cors_origins=(ORIGIN,), **api_over)
    app = create_app(cfg, api, db=db if db is not None else AsyncMongoMockClient()["agent"], llm=llm)
    with Running(app, free_port()) as srv:
        yield srv, app


def H(token):
    return {"Authorization": f"Bearer {token}"}


def events(response) -> list[tuple[str, dict]]:
    out, name = [], None
    for line in response.iter_lines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            out.append((name, json.loads(line[6:])))
    return out


def ask(srv, token, thread, text):
    with httpx.stream("POST", f"{srv.url}/api/agent/threads/{thread}/messages", headers=H(token), json={"content": text}, timeout=60) as r:
        assert r.status_code == 200, r.read()
        return events(r)


def new_thread(srv, token):
    r = httpx.post(f"{srv.url}/api/agent/threads", headers=H(token), json={})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_requests_without_a_valid_login_are_refused(backend):
    with agent(backend, scripted(say("x"))) as (srv, _):
        for path in ("/api/agent/threads",):
            assert httpx.get(srv.url + path).status_code == 401
            r = httpx.get(srv.url + path, headers=H("not-a-real-token"))
            assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
        assert httpx.post(srv.url + "/api/agent/threads", headers={"Authorization": "Basic abc"}).status_code == 401


def test_a_question_streams_steps_then_the_verified_answer_and_is_saved(backend, tokens):
    llm = scripted(call("get_recommendations"), say("backend: scale_down from 2 to 1 replicas."))
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        evs = ask(srv, tokens["eng"], tid, "What should I scale?")
        assert [e for e, _ in evs] == ["user_message", "tool_call", "tool_result", "final"]
        final = evs[-1][1]["message"]
        assert final["role"] == "assistant" and final["verified"] is True and final["error"] is None
        assert final["tools"][0]["name"] == "get_recommendations" and final["tools"][0]["ok"] is True
        saved = httpx.get(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["eng"])).json()
        assert [m["role"] for m in saved["messages"]] == ["user", "assistant"]
        assert saved["messages"][1]["content"] == final["content"] and saved["title"] == "What should I scale?"
        assert saved["message_count"] == 2
        listing = httpx.get(f"{srv.url}/api/agent/threads", headers=H(tokens["eng"])).json()["threads"]
        assert [t["id"] for t in listing] == [tid] and "messages" not in listing[0]


def test_an_unverified_answer_is_stored_with_its_flag_and_the_numbers(backend, tokens):
    llm = scripted(say("CPU is 87.3%."), say("CPU is 91.2%."))
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        evs = ask(srv, tokens["eng"], tid, "How is backend?")
        assert "retry" in [e for e, _ in evs]
        m = evs[-1][1]["message"]
        assert m["verified"] is False and m["unsupported"] == ["91.2%"] and "Not verified" in m["content"]


def test_conversations_are_private_to_their_owner_even_from_admins(backend, tokens):
    with agent(backend, scripted(say("ok"))) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        for who in ("view", "admin"):
            h = H(tokens[who])
            assert httpx.get(f"{srv.url}/api/agent/threads/{tid}", headers=h).status_code == 404
            assert httpx.delete(f"{srv.url}/api/agent/threads/{tid}", headers=h).status_code == 404
            assert httpx.post(f"{srv.url}/api/agent/threads/{tid}/messages", headers=h, json={"content": "hi"}).status_code == 404
            assert httpx.get(f"{srv.url}/api/agent/threads", headers=h).json()["threads"] == []
        assert httpx.get(f"{srv.url}/api/agent/threads/not-an-id", headers=H(tokens["eng"])).status_code == 404


def test_follow_up_questions_see_the_earlier_turns(backend, tokens):
    llm = scripted(say("First answer."), say("Second answer."))
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        ask(srv, tokens["eng"], tid, "first question")
        ask(srv, tokens["eng"], tid, "and the follow up?")
        texts = [m.content for m in llm.seen[1]["messages"] if not m.type == "system"]
        assert texts == ["first question", "First answer.", "and the follow up?"]


def test_a_second_question_while_one_is_running_is_refused(backend, tokens):
    llm = scripted(say("slow answer"), delay=1.5)
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        with httpx.stream("POST", f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["eng"]), json={"content": "one"}, timeout=30) as first:
            lines = first.iter_lines()  # keep a reference: dropping the iterator would close the connection
            next(lines)  # the stream has started, the run is in flight
            r = httpx.post(f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["eng"]), json={"content": "two"})
            assert r.status_code == 409 and r.json()["error"]["code"] == "thread_busy"
            assert httpx.delete(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["eng"])).status_code == 409
            list(lines)
        assert ask(srv, tokens["eng"], tid, "three")[-1][0] == "final"  # the lock was released


def test_closing_the_stream_records_a_stopped_answer_and_frees_the_thread(backend, tokens):
    llm = scripted(say("never delivered"), delay=3)
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        with httpx.stream("POST", f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["eng"]), json={"content": "stop me"}, timeout=30) as r:
            next(r.iter_lines())
        for _ in range(40):
            msgs = httpx.get(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["eng"])).json()["messages"]
            if len(msgs) == 2:
                break
            time.sleep(0.1)
        assert [m["role"] for m in msgs] == ["user", "assistant"] and msgs[1]["error"] == "cancelled" and msgs[1]["verified"] is False
        llm.delay = 0
        evs = ask(srv, tokens["eng"], tid, "again")
        assert evs[-1][1]["message"]["error"] is None
        # a stopped answer is not replayed to the model
        assert "Stopped before" not in " ".join(m.content for m in llm.seen[-1]["messages"])


@pytest.mark.parametrize("body,status,code", [({"content": ""}, 422, "empty_message"), ({"content": "  \x00 "}, 422, "empty_message"),
                                              ({"content": "x" * 2001}, 422, "message_too_long"), ({}, 422, "invalid_request")])
def test_bad_messages_are_rejected_before_the_model_runs(backend, tokens, body, status, code):
    llm = scripted(say("unused"))
    with agent(backend, llm) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        r = httpx.post(f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["eng"]), json=body)
        assert r.status_code == status and r.json()["error"]["code"] == code and llm.seen == []


def test_a_full_thread_asks_for_a_new_conversation(backend, tokens):
    with agent(backend, scripted(say("ok")), max_thread_messages=2) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        ask(srv, tokens["eng"], tid, "one")
        r = httpx.post(f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["eng"]), json={"content": "two"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "thread_full"


def test_delete_removes_the_thread(backend, tokens):
    with agent(backend, scripted(say("ok"))) as (srv, _):
        tid = new_thread(srv, tokens["eng"])
        assert httpx.delete(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["eng"])).status_code == 204
        assert httpx.get(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["eng"])).status_code == 404


def test_the_agent_acts_as_the_caller_and_the_token_is_never_stored_or_streamed(backend, tokens):
    from mongomock_motor import AsyncMongoMockClient

    db = AsyncMongoMockClient()["agent"]
    llm = scripted(call("get_audit_log", {"limit": 50}), say("done"))
    with agent(backend, llm, db=db) as (srv, _):
        tid = new_thread(srv, tokens["view"])
        with httpx.stream("POST", f"{srv.url}/api/agent/threads/{tid}/messages", headers=H(tokens["view"]), json={"content": "audit?"}, timeout=60) as r:
            raw = "".join(r.iter_text())
        seen = " ".join(m.content for m in llm.seen[1]["messages"] if m.type == "tool")
        assert "view@akoa.dev" in seen and "admin@akoa.dev" not in seen
        assert tokens["view"] not in raw
        stored = httpx.get(f"{srv.url}/api/agent/threads/{tid}", headers=H(tokens["view"])).text
        assert tokens["view"] not in stored


def test_cors_allows_only_the_configured_frontend_origin(backend):
    with agent(backend, scripted(say("ok"))) as (srv, _):
        pre = lambda origin: httpx.options(f"{srv.url}/api/agent/threads", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
        assert pre(ORIGIN).headers.get("access-control-allow-origin") == ORIGIN
        assert "access-control-allow-origin" not in pre("http://evil.example").headers


def test_health_reports_the_model_and_whether_ollama_is_reachable(backend):
    with agent(backend, scripted(say("ok")), cfg_over={"ollama_url": "http://127.0.0.1:9"}) as (srv, _):
        h = httpx.get(f"{srv.url}/api/agent/health").json()
        assert h == {"status": "ok", "model": "qwen3:8b", "mode": "read-only", "tiers": ["T0"], "ollama": False, "model_available": False}


def test_a_database_outage_is_a_clear_503_not_a_crash(backend, tokens):
    from pymongo.errors import ServerSelectionTimeoutError

    class Broken:
        def __getattr__(self, name):
            raise ServerSelectionTimeoutError("down")

    with agent(backend, scripted(say("ok")), db=Broken()) as (srv, _):
        r = httpx.get(f"{srv.url}/api/agent/threads", headers=H(tokens["eng"]))
        assert r.status_code == 503 and r.json()["error"]["code"] == "database_unavailable"


def test_unreachable_backend_is_a_502_with_a_clear_message(tokens):
    from mongomock_motor import AsyncMongoMockClient

    app = create_app(AgentConfig(api_url="http://127.0.0.1:9"), ApiConfig(), db=AsyncMongoMockClient()["a"], llm=scripted(say("x")))
    with Running(app, free_port()) as srv:
        r = httpx.get(f"{srv.url}/api/agent/threads", headers=H(tokens["eng"]))
        assert r.status_code == 502 and r.json()["error"]["code"] == "backend_unreachable"


def test_api_config_from_env():
    c = ApiConfig.from_env({"AKOA_AGENT_PORT": "9100", "AKOA_AGENT_CORS_ORIGINS": "http://a:1/, http://b:2", "AKOA_MONGO_DB": "x"})
    assert (c.port, c.cors_origins, c.mongo_db, c.max_concurrent) == (9100, ("http://a:1", "http://b:2"), "x", 2)
    with pytest.raises(SystemExit):
        ApiConfig.from_env({"AKOA_AGENT_PORT": "nope"})
