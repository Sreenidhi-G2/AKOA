# akoa-mcp

Read-only (tier T0) AKOA tools for the AKOA agent, served over MCP. Place this folder next to `apis/`:

```
akoa/
├── apis/        # backend
└── akoa-mcp/    # this
```

## Tools (14)
`list_services` `get_service` `get_cluster_overview` `get_metrics` `get_costs` `estimate_cost`
`get_recommendations` `get_recommendation` `get_policy` `get_scaling_actions` `get_scaling_action`
`get_execution_info` `get_audit_log` `get_health`

Guarantees (each one is covered by a test):
- The backend client can only `GET`. There is no write method in the code.
- No tool can approve, reject, scale or change anything.
- Service names, ranges, ids and limits are validated before any backend call is made.
- The backend's own role checks and audit trail apply: a viewer's agent sees only what a viewer sees.
- Results are compact: time series become stats plus a few points, lists are capped and say when they were cut.
- Free text written by people (notes, audit summaries) is capped, cleaned and flagged `untrusted_text`.

## Install and test
```powershell
cd akoa-mcp
python -m pip install -r requirements-dev.txt
python -m pytest
```
The integration tests start the real backend from `..\apis` (mocked MongoDB, fake Prometheus). If the
backend is elsewhere: `$env:AKOA_BACKEND_DIR = "C:\path\to\apis"`.

## Run
Settings (environment variables):

| Variable | Default | |
|---|---|---|
| `AKOA_API_URL` | `http://localhost:8080` | Backend base URL |
| `AKOA_API_TOKEN` | none | stdio mode: the user's JWT, set by whoever starts the process |
| `AKOA_MCP_TIMEOUT_S` | 20 | per backend request |
| `AKOA_MCP_MAX_ITEMS` | 25 | cap on any list |
| `AKOA_MCP_MAX_TEXT` | 300 | cap on any free-text field |
| `AKOA_MCP_METRIC_POINTS` | 12 | sample points per metric series |

```powershell
# stdio: how the agent starts it (one process per user session, token in its environment)
$env:AKOA_API_URL = "http://localhost:8080"; $env:AKOA_API_TOKEN = "<jwt>"
python -m akoa_mcp

# HTTP: callers send their own  Authorization: Bearer <jwt>  header (leave AKOA_API_TOKEN unset)
python -m akoa_mcp --transport http --port 8090      # endpoint: http://127.0.0.1:8090/mcp
```
Try the tools interactively: `npx @modelcontextprotocol/inspector python -m akoa_mcp`.

## Where this stops
Only T0 exists. A future T1 "propose" tool would live in a separate module with its own tests, so this
server stays provably read-only.
