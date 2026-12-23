# AKOA: Autonomous Kubernetes Operations Agent

AKOA observes a Kubernetes environment, works out what it costs and where resources are wasted, recommends changes, and (only after a human approves) applies them safely. An AI copilot answers questions about the cluster, read-only.

> **Core idea:** Observe → Understand → Decide → Act. A deterministic policy engine sits between any AI suggestion and Kubernetes. The LLM explains and proposes; it never executes, sends email, or bypasses policy.

---

## 1. Project status

| Part | Status |
|---|---|
| Local Kubernetes (Minikube), 11 demo services (Helm chart), Prometheus + Grafana | Done |
| Load generator and dataset tools | Done |
| AKOA API: services, metrics, overview, costs | Done |
| Policy engine and recommendations (`policy.yaml`) | Done |
| Approve / reject / execute pipeline (dry-run by default), audit log | Done |
| Accounts: login, roles (viewer / engineer / admin), profile, settings (MongoDB) | Done |
| Web UI (React) | Done, wired to the API |
| `akoa-mcp`: read-only tools over MCP | Done |
| `akoa-agent`: LangGraph copilot (Qwen3 8B via Ollama), HTTP API, LangGraph Studio | Done, read-only |
| Right-sizing from measured usage (requests vs p95) | Not built |
| Agent *proposing* changes (human still approves) | Planned |
| Load forecasting | On hold |

## 2. Architecture

```
 loadgen ──► demo services (11, namespace default) ──/metrics──► Prometheus + kube-state-metrics + cAdvisor
                                                                        │
                                                                        ▼
 Browser (React UI) ───────────────────────────────► AKOA API  (FastAPI, :8100)
   │        ▲   login, data, approve/reject            │  policy engine · cost engine · MongoDB (users, audit, actions)
   │        │                                          │  live mode only: scale a Deployment via the Kubernetes API
   │        │                                          ▲
   │        └──── SSE (steps + answer) ──── Agent API (FastAPI, :8200) ── threads in MongoDB
   │                                              │
   └── Copilot page                               ▼
                                         LangGraph: guard → agent ⇄ tools → verify
                                                  │                │
                                          Qwen3 8B (Ollama)   akoa-mcp (stdio) ── GET only ──► AKOA API
```

The user's own login token is passed all the way down (UI → agent API → MCP → AKOA API), so the backend's roles and audit apply to the agent exactly as they do to a person.

## 3. Safety model

- **Nothing changes the cluster without a human.** Recommendations are produced by `policy.yaml` rules; approving one is a human action with a role check. High-risk actions (such as scaling to zero) need an admin and a typed confirmation phrase.
- **Dry-run by default.** `AKOA_EXECUTION_MODE=dry_run` runs the role, confirmation and safety checks and records every approval (the cooldown applies in live mode only), but sends nothing to Kubernetes. `live` scales a Deployment through the `scale` subresource, and that is all the code can do.
- **Guard rails on execution:** minimum replicas, maximum step, cooldown between changes to one service, post-change verification, and an audit record for every step.
- **The copilot is read-only.** It is offered only tools declared tier T0 (read). It has no approve or execute tool, and the agent never holds approver authority.
- **Every number it quotes is checked.** The verifier requires each number and id in an answer to appear in that run's tool output. A failed check gets one retry, then the answer is returned flagged "Not verified".
- **Tool output is data, not instructions.** The model is told so, and the UI renders answers as plain text (no HTML, no links).

## 4. Repository layout

```
akoa/
├── apis/           AKOA API (FastAPI): routes, policy + cost engines, accounts, pipeline
│   ├── policy.yaml  pricing.yaml  dependencies.yaml     (edit these)
│   └── tests/       no cluster, no MongoDB needed
├── akoa-mcp/       Read-only AKOA tools over MCP (14 tools)
├── akoa-agent/     LangGraph copilot, CLI, agent HTTP API, Studio entry point
├── chart/          Helm chart for the 11 demo services
├── k8s/            Raw manifests (including the API's RBAC: akoa-api-rbac.yaml)
├── services/       Demo apps (each exposes /, /health, /work, /metrics)
└── tools/          loadgen.py, diurnal.py, collector_v2.py (older: runner.py, collector.py)
```
The React frontend (TanStack Start + Vite) lives in its own folder, `Frontend/`.

`db-service`-style idle services are deliberate: they are the ground truth for waste detection.

## 5. Prerequisites

| Tool | Notes |
|---|---|
| Docker (Desktop on Windows/macOS) | Must be running |
| [Minikube](https://minikube.sigs.k8s.io/docs/start/), kubectl, [Helm](https://helm.sh/docs/intro/install/) 3.x/4.x | Docker driver |
| Python 3.10+ | API, MCP, agent. LangGraph Studio needs **3.11+** |
| MongoDB | Users, audit, agent conversations. `docker run -d -p 27017:27017 mongo:7` is enough |
| Node 18+ | Frontend |
| [Ollama](https://ollama.com) + `qwen3:8b` | Copilot only. About 6 GB free RAM; use `qwen3:4b` if memory is tight |
| ~6 GB free RAM for Minikube | The monitoring stack is memory-hungry |

**Windows:** run `minikube`, `kubectl`, `helm` and `python` from the same PowerShell. Python can run from a `\\wsl.localhost\...` path, but SQLite-backed tools (LangGraph Studio) cannot; see Troubleshooting. Always install with `python -m pip` so the package goes to the same Python that runs it.

## 6. Quick start

### 6.1 Cluster and monitoring

```
minikube start --cpus=4 --memory=6144
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm install monitoring prometheus-community/kube-prometheus-stack -n monitoring --create-namespace --set prometheus.prometheusSpec.retention=14d --set "prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage=5Gi" --set "prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.accessModes[0]=ReadWriteOnce"
kubectl get pods -n monitoring        # wait until all Running (2-5 min)
```
Install this **before** the services: the ServiceMonitor needs the CRDs this chart creates.

### 6.2 Demo services

Deployments use `imagePullPolicy: Never`, so images must be built **inside** Minikube, and each tag must be built from **its own** folder. Image names and tags are in `chart/values.yaml`. Example:

```
minikube image build -t akoa-backend:1.0 ./services/backend
# ...repeat for each service listed in chart/values.yaml
helm install akoa ./chart
kubectl get pods,svc
```
All pods should be `Running` and `1/1`. `ErrImageNeverPull` means an image is missing or tagged from the wrong folder (see Troubleshooting).

### 6.3 Prometheus access

Leave this running in its own terminal; the API and collector read from it:
```
kubectl -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090
```
Check <http://localhost:9090/targets>: the `akoa-services` targets should all be UP.

### 6.4 AKOA API

```
cd apis
python -m venv .venv          # activate: .\.venv\Scripts\Activate.ps1  |  source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest              # no cluster or MongoDB needed
```
Set the environment (PowerShell shown; use `export` in bash):
```
$env:AKOA_SERVICES      = "<comma-separated Service names from your cluster>"
$env:AKOA_MONGO_URL     = "mongodb://localhost:27017"
$env:AKOA_REQUIRE_AUTH  = "true"
$env:AKOA_JWT_SECRET    = "<32+ random characters>"      # python -c "import secrets;print(secrets.token_urlsafe(48))"
$env:AKOA_ADMIN_EMAIL   = "you@example.com"              # first run only: creates the first admin
$env:AKOA_ADMIN_PASSWORD = "<10+ characters>"            # remove after the first start
$env:AKOA_EXECUTION_MODE = "dry_run"                     # leave as dry_run until you trust it
uvicorn app.main:app --port 8100
```
Interactive docs: <http://localhost:8100/docs>. Keep secrets in a `.env` that is **not committed**; never paste them into chats or logs. Without `AKOA_JWT_SECRET` the API uses a random one and every restart signs everyone out.

For `live` mode the API needs credentials that can `get`/`patch` `deployments/scale`: in-cluster it uses a service account (`k8s/akoa-api-rbac.yaml`); locally it uses your kubeconfig, and it needs `pip install kubernetes` (already in `requirements.txt`).

### 6.5 Frontend

```
cd Frontend
npm install
npm run dev
```
Defaults: API at `http://localhost:8100` (`VITE_AKOA_API_BASE_URL`), Copilot service at `http://localhost:8200` (`VITE_AKOA_AGENT_BASE_URL`). If the dev server's origin is not `http://localhost:5173`, set `AKOA_CORS_ORIGINS` for the API (and `AKOA_AGENT_CORS_ORIGINS` for the agent API; it already allows 8080, 5173 and 3000).

### 6.6 Copilot (agent)

```
ollama pull qwen3:8b
cd akoa-agent
python -m pip install -r requirements.txt
$env:AKOA_API_URL = "http://localhost:8100"
python -m akoa_agent.api        # Copilot service on http://127.0.0.1:8200  (run from the akoa-agent folder)
```
- Try it without the UI: `python -m akoa_agent` (asks for your AKOA email and password).
- `akoa-mcp` needs no separate start: the agent launches it as a child process. If it is not next to `akoa-agent`, set `AKOA_AGENT_MCP_DIR`.
- See the graph run step by step in LangGraph Studio: `akoa-agent/README.md`.

## 7. AKOA API

Base URL `http://localhost:8100`. With `AKOA_REQUIRE_AUTH=true`, every route except `/api/health` needs a login token.

| Endpoint | Returns / does | Role |
|---|---|---|
| `GET /api/health` | API up, Prometheus reachable | public |
| `POST /api/auth/login`, `POST /api/auth/logout` | Sign in (returns a token) / out | public / any |
| `GET, PATCH /api/me`, `POST /api/me/password` | Own profile, password | any |
| `GET, PATCH /api/settings` | User settings | any |
| `GET, POST /api/users`, `PATCH /api/users/{id}` | User management | admin |
| `GET /api/overview` | Summary tiles, service table, telemetry source (facts only) | viewer |
| `GET /api/services`, `/api/services/{name}` | Status, replicas, CPU/memory vs request, req/s, errors, latency, pods | viewer |
| `GET /api/metrics/{name}?range=15m\|1h\|6h\|24h\|7d` | Time series with min/avg/max/last | viewer |
| `GET /api/costs?usage_window=10m\|1h\|6h\|24h&profile=` | Allocated, used and unused monthly cost per service | viewer |
| `GET /api/costs/estimate?service=&replicas=&profile=`, `/api/costs/profiles` | What-if cost; pricing profiles | viewer |
| `GET /api/policy` | The active `policy.yaml` | viewer |
| `GET /api/recommendations`, `/{id}` | Recommendations with risk, confidence, reasons, the rule that fired | viewer |
| `POST /api/recommendations/{id}/approve`, `/reject` | Decide on a recommendation | engineer (high risk: admin + typed confirmation) |
| `GET /api/scaling-actions`, `/{id}` | Every approved/rejected/applied action and its outcome | viewer |
| `GET /api/execution` | Execution mode, cooldown, verification settings | viewer |
| `GET /api/actions` | Audit log (admins see all, others their own) | viewer |

Errors share one shape: `{"error": {"code", "message"}}`. If Prometheus is unreachable you get `503 telemetry_unavailable`.

**How to read the numbers**
- **CPU %** is usage as a percentage of the CPU **request**, so it can exceed 100%.
- **Status** is Healthy, Underutilized, Warning, Degraded, Critical or Unknown, with `status_reasons`.
- **`req_rate`**: `0` means scraped and idle; `null` means not scraped, so AKOA can't call it idle.
- **Costs are modeled.** Minikube has no bill. Allocated cost is what the *requested* CPU/memory would cost on the selected profile; used cost applies the same rates to average actual usage. Every response carries an `assumptions` block.
- **Latency** is a mean, not a p95.

## 8. Policy and approvals

`apis/policy.yaml` holds every threshold the policy engine uses, and `GET /api/policy` echoes it, so a recommendation can always be traced to its rule. It sets lookback windows (scale-up, scale-down, idle), the share of the window that must contain data, CPU thresholds, minimum/maximum replicas and step size, scale-to-zero (offered only as high risk), headroom, and `safety` flags (low-risk actions still need a human unless you turn that off).

Flow: **recommend** (recomputed on demand, cached and concurrency-limited) → **approve or reject** (role-checked, recorded) → **execute** (dry-run or live, with cooldown and pre-checks) → **verify** the Deployment settled → **audit**.

Demo tip: the default scale-up lookback is 30 minutes with 80% sustained, which is longer than a short load test. For demos, set `scale_up: 5m` in `policy.yaml`.

## 9. The copilot

```
guard → agent ⇄ tools → verify
```
- **guard**: rejects empty or oversized questions and strips junk before the model is called.
- **agent**: Qwen3 8B (local, via Ollama) decides which tool to call, or writes the answer.
- **tools**: runs only allowlisted read-only tools, with a budget (6 calls), timeouts, size caps, and repeat-call caching.
- **verify**: every number and id in the answer must appear in this run's tool output, otherwise one retry, then a "Not verified" flag.

Conversations are stored per user in MongoDB (`agent_threads`) and are private to their owner, admins included. Answers stream as events: tool steps first, then the checked answer. The Copilot page shows the steps, a Verified / Not verified badge, and a Stop button.

Limits, stated plainly: it is read-only; cost figures are modeled; it does not yet compare requests and limits with measured p95 usage, so over-requested pods are not flagged as waste.

## 10. Configuration

**AKOA API** (all optional unless noted)

| Variable | Default |
|---|---|
| `AKOA_PROMETHEUS_URL` | `http://localhost:9090` |
| `AKOA_NAMESPACE` | `default` |
| `AKOA_SERVICES` | allowlist of Service names (set it to match your cluster) |
| `AKOA_ENVIRONMENT` | `Development / Minikube` |
| `AKOA_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` |
| `AKOA_PRICING_FILE`, `AKOA_DEPENDENCIES_FILE`, `AKOA_POLICY_FILE` | the YAML files in `apis/` |
| `AKOA_MONGO_URL`, `AKOA_MONGO_DB` | `mongodb://localhost:27017`, `akoa` |
| `AKOA_REQUIRE_AUTH` | `false`; set `true` for any shared use |
| `AKOA_JWT_SECRET`, `AKOA_JWT_TTL_MIN` | random per start; 60 minutes |
| `AKOA_ADMIN_EMAIL`, `AKOA_ADMIN_PASSWORD` | first admin, created only when no users exist |
| `AKOA_EXECUTION_MODE` | `dry_run` (or `live`) |
| `AKOA_COOLDOWN_MIN`, `AKOA_VERIFY_TIMEOUT_S`, `AKOA_VERIFY_POLL_S` | 10, 60, 2 |
| `AKOA_WARN_CPU_PCT`, `AKOA_IDLE_CPU_PCT`, `AKOA_IDLE_REQ_RATE`, `AKOA_WARN_ERROR_RATE`, `AKOA_DEGRADED_ERROR_RATE`, `AKOA_RESTART_WARN_1H`, `AKOA_RATE_WINDOW` | status thresholds |

**Agent** (`AKOA_API_URL` default `http://localhost:8100`): `AKOA_AGENT_MODEL` (`qwen3:8b`), `AKOA_AGENT_OLLAMA_URL`, `AKOA_AGENT_NUM_CTX` (16384), `AKOA_AGENT_MAX_TOOL_CALLS`, `AKOA_AGENT_RUN_TIMEOUT_S`, `AKOA_AGENT_MCP_DIR`, `AKOA_AGENT_TOKEN`, and for the HTTP service `AKOA_AGENT_PORT` (8200), `AKOA_AGENT_CORS_ORIGINS`, `AKOA_AGENT_MAX_CONCURRENT`. Full list in `akoa-agent/README.md`.

**`pricing.yaml`** holds the cost model: currency, exchange rate, hours per month, `simulation_multiplier` (set `10` to model production-sized pods and say so in any write-up), and provider profiles. The shipped AWS Fargate (US East) rates and the ₹/USD reference rate were taken in October 2026; update both periodically. A bad file stops the API at startup with a clear message.

## 11. Load and datasets

`tools/loadgen.py` generates load to every service (it finds Services labeled `monitoring=akoa` through `kubectl port-forward`) with per-service profiles: idle, steady, ramp, pressure, spike, diurnal, bursty, noisy. Run `python tools/loadgen.py --help` for options.

`tools/diurnal.py` plays a compressed day/night workload with random spikes and a replica schedule, and writes a per-second ground-truth log; `tools/collector_v2.py` pulls the matching Prometheus data into a CSV:
```
python diurnal.py http://127.0.0.1:<tunnel-port> --period 1800 --days 4 --seed 1 --scale "0.3:2,0.6:3,0.8:1"
python collector_v2.py --start 2026-10-15T20:00:00 --end 2026-10-15T22:00:00 --log load_log.csv --out run1.csv
```
Do not restart a deployment during a run: the port changes and the load silently stops. Hold one run out for testing any future model.

## 12. Tests

| Part | Command (from its folder) |
|---|---|
| API | `python -m pytest` (needs `requirements-dev.txt`; no cluster or MongoDB) |
| akoa-mcp | `python -m pytest` (starts the real API with a fake Prometheus) |
| akoa-agent | `python -m pytest` (scripted model, real MCP server and real API) |
| Frontend | `npm test` (or `npx vitest run`) |

The agent and MCP tests need the API folder (`AKOA_BACKEND_DIR`, default `../apis`).

## 13. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ErrImageNeverPull` | Image not built inside Minikube, or built from the wrong folder | Rebuild with `minikube image build -t <tag> ./services/<that service>`, then `kubectl delete pod -l app=<name>` |
| `helm install` creates no pods | Template files not in `chart/templates/` | Check the chart layout |
| `kubectl`/`helm`: `localhost:8080 connection refused` | Shell has no kubeconfig (WSL vs Windows mix) | Use the shell where Minikube was started |
| API `503 telemetry_unavailable` | Prometheus port-forward not running | Start it (6.3) |
| UI gets 401 right after sign-in | Token expired, or the API restarted without a fixed `AKOA_JWT_SECRET` | Sign in again; set the secret |
| Browser CORS error from the UI | Frontend origin not allowed | Add it to `AKOA_CORS_ORIGINS` (API) or `AKOA_AGENT_CORS_ORIGINS` (agent) |
| `No module named akoa_agent.api` | Wrong folder, or file in the wrong place | Run from `akoa-agent/` (the folder that contains `akoa_agent/`); `api.py` and `config.py` belong inside `akoa_agent/`. The module name uses an underscore |
| Copilot says "Copilot offline" | Agent API not running | `python -m akoa_agent.api` |
| Copilot says "Model server down" / "Model not pulled" | Ollama not running, or no model | Start Ollama; `ollama pull qwen3:8b` |
| Agent works against the wrong backend | A stale `AKOA_API_URL`, or another service on that port | `echo $env:AKOA_API_URL`; the MCP server logs which backend it uses at startup |
| Studio: `database is locked (SQLITE_BUSY)` | Studio's SQLite store on a `\\wsl.localhost` share | Run `langgraph dev` from a local Windows folder (see `akoa-agent/README.md`) |
| Studio: `colorama` error on Windows | Missing optional dependency | `python -m pip install colorama` |
| `mcp` import errors after installing the Studio CLI | The CLI pulls `mcp` 2.x; the agent needs 1.x | `python -m pip install "mcp>=1.24,<2"` |
| Short burst of errors when scaling up | New pods get traffic before the app is listening | Add readiness probes (below) |

## 14. Known gaps

- **Right-sizing is not implemented.** Costs and recommendations are based on declared requests and observed load; AKOA does not yet compare requests and limits with measured p95 CPU/memory to flag over-requested pods. This is the next signal to add (as another read-only tool, so the verifier covers it).
- **Readiness probes** are not on all demo Deployments; scaling up can briefly send traffic to pods that are not listening yet.
- Only the AWS Fargate pricing profile is verified. Costs are always estimates, never billing data.
- Forecasting is on hold. Until it exists, nothing is eligible for automatic execution.
- Login tokens are kept in the browser's `localStorage`, a known trade-off for this stage.
- Services that report no requests show `available: false` instead of an invented number.

## 15. Cleanup

```
helm uninstall akoa
helm uninstall monitoring -n monitoring
minikube delete        # removes the whole cluster and its data
```

## 16. Design principles

- **No fake intelligence.** Anything shown to a user is measured, configured, or clearly labeled as modeled or demo data.
- **Deterministic policy gates every action.** The LLM can explain and propose; policy and human approval decide.
- **The agent is the user.** It carries the caller's identity; it never has more authority than the person asking.
- **Explainable outputs.** Statuses, costs and recommendations carry their reasons and assumptions; answers carry their evidence.
- **Bottom-up build order.** Measure first, then model, then decide, then act.