# akoa-agent — read-only AKOA copilot (LangGraph + Qwen3 8B via Ollama)

Answers questions about your cluster using the 14 read-only `akoa-mcp` tools. It cannot change anything.

**Safety model**
- Runs *as the logged-in user*: their JWT goes to the MCP server, which forwards it to the backend. Backend roles and audit apply. The token is never put in model context, results or events.
- Only tools declared tier **T0** (read) are offered (default deny). Calling any other tool name is refused and logged.
- Budgets: 6 tool calls, 8 model calls, 120 s per question. Repeat calls are served from the run's own results.
- **Verifier**: every number and id (`rec-…`, 32-hex) in the answer must appear in this run's tool results or in your own message. One retry with feedback, otherwise the answer is returned with a "Not verified against tool data" footer.
- Tool text is treated as data (the system prompt says so; MCP flags free text as `untrusted_text`).

## Setup
```powershell
ollama pull qwen3:8b            # needs ~6 GB RAM/VRAM free; AKOA_AGENT_MODEL=qwen3:4b if tight
cd akoa-agent
python -m pip install -r requirements.txt
# backend must be running (default http://localhost:8100) with auth on
python -m akoa_agent            # asks for your AKOA email/password
```
Env (all optional): `AKOA_API_URL`, `AKOA_AGENT_MODEL` (qwen3:8b), `AKOA_AGENT_OLLAMA_URL`, `AKOA_AGENT_NUM_CTX` (16384), `AKOA_AGENT_THINK` (false), `AKOA_AGENT_MAX_TOOL_CALLS`, `AKOA_AGENT_RUN_TIMEOUT_S`, `AKOA_AGENT_MCP_DIR` (default `../akoa-mcp`), `AKOA_AGENT_TOKEN` (skip the login prompt).

## Copilot page API
```powershell
python -m akoa_agent.api        # http://127.0.0.1:8200 (needs MongoDB, the backend, Ollama)
```
The frontend talks to it at `VITE_AKOA_AGENT_BASE_URL` (default `http://localhost:8200`). It checks the caller's token with the backend (`GET /api/me`), keeps conversations in MongoDB (`agent_threads`, private to their owner) and streams each answer as Server-Sent Events. Env (optional): `AKOA_AGENT_PORT`, `AKOA_AGENT_HOST`, `AKOA_AGENT_CORS_ORIGINS` (comma list; default includes localhost:8080/5173/3000), `AKOA_MONGO_URL`, `AKOA_MONGO_DB`, `AKOA_AGENT_MAX_CONCURRENT` (2).

## Tests
```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```
Needs the backend folder (`AKOA_BACKEND_DIR`, default `../apis`) and `akoa-mcp`. The model is scripted in tests; they use the real MCP server and real backend. Real Qwen behaviour is checked by trying the CLI.