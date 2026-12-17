# AgentGate Backend

AgentGate is an enterprise-grade autonomous Software Engineering (SWE) agent backend powered by LangGraph, FastAPI, Model Context Protocol (MCP), and E2B Sandbox execution with built-in Human-In-The-Loop (HITL) guardrails.

## Features

- **Multi-Agent StateGraph**: Structured orchestration spanning Guardrail, Supervisor, Research, Fix & Test, Verification, Reviewer, HITL Approval, and PR Agent.
- **Human-In-The-Loop (HITL)**: Risk-driven intervention powered by LangGraph checkpointers (`PostgresSaver`) allowing safe pause, review, and resume of runs.
- **Isolated Execution**: Low-level E2B cloud sandbox runtime for safe patch application and test suite execution.
- **MCP Integration**: Internal MCP server (SSE transport) exposing `parse_test_output` and `compute_risk_score` tools at `/tools`, protected by `X-Internal-Token` secret-header auth. Multi-server MCP client supporting GitHub REST and Git Data API integrations.
- **Real-Time Streaming**: Server-Sent Events (SSE) streaming run state and agent actions in real time.
- **Postgres Persistence**: Persists run metadata and LangGraph state checkpoints with `psycopg_pool` and `PostgresSaver`.

## Security Measures

| Layer | Measure | Implementation |
|-------|---------|----------------|
| **MCP Endpoint Auth** | `X-Internal-Token` header required on all `/tools` paths | `MCPAuthMiddleware` (raw ASGI middleware); returns 403 if missing/wrong/empty |
| **Production Boot Guard** | App refuses to start in production without `MCP_INTERNAL_TOKEN` and non-empty `ALLOWED_REPOS` | `config.py` model_validator |
| **CORS Headers** | Explicit `allow_headers` list (no `["*"]`) | `main.py` — includes `x-access-code`, `last-event-id`, `cache-control`, etc. |
| **Security Headers** | HSTS, X-Content-Type-Options, Referrer-Policy, X-Frame-Options: DENY | `security_headers_middleware` on all responses |
| **Repo Slug Validation** | `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$` before any GitHub API URL or sandbox command | `_validate_repo_slug()` in `mcp_client.py` and `e2b_sandbox.py` |
| **Fail-Closed Tool Calls** | MCP tool failure/timeout → risk=1.0 (high risk → HITL) or tests="failed" → human approval | `tool_gateway.py` |
| **Token Isolation** | Per-run GitHub tokens; cleared after execution; never stored in LangGraph checkpoints | `token_store.py` |
| **Secret Redaction** | PATs/Bearer tokens stripped from logs and error responses | `utils/redaction.py` |
| **Sandbox Safety** | Sandbox killed before HITL; 500 KB patch cap; no tokens in sandbox commands | `e2b_sandbox.py`, `nodes.py` |

## Architecture Overview

```
backend/
├── README.md
├── pyproject.toml
├── uv.lock
├── .env                          # gitignored; contains MCP_INTERNAL_TOKEN locally
├── .env.example                  # template with all env var docs
├── .gitignore                    # ignores __pycache__, *.pyc, .env, node_modules, dist, build
├── Dockerfile
├── docker-compose.yml            # Postgres + API
├── .dockerignore
│
├── src/
│   └── app/
│       ├── main.py               # FastAPI app, lifespan, CORS, security headers, mounts /tools MCP app
│       ├── config.py             # pydantic-settings: keys, thresholds, allowed repos, MCP token, production guards
│       │
│       ├── api/
│       │   ├── routes.py         # POST /runs, GET /runs/{id}/stream (SSE), POST /runs/{id}/resume, GET /runs/{id}/state
│       │   └── schemas.py        # request/response models, StreamEvent, ResumeBody
│       │
│       ├── agents/
│       │   ├── graph.py          # StateGraph assembly, edges, compile(checkpointer, interrupt_before=["hitl"])
│       │   ├── state.py          # SWEState TypedDict
│       │   ├── nodes.py          # guardrail, supervisor, research, fix_test, verify, reviewer, hitl, pr_agent
│       │   ├── routing.py        # Conditional edge functions (pure Python)
│       │   └── prompts.py        # Prompt constants per agent node
│       │
│       ├── tools/
│       │   ├── mcp_client.py     # GitHubRestClient (GitHub REST/Git Data API), repo slug validation
│       │   ├── mcp_tools.py      # tool lookup helpers, per-node tool subsets
│       │   ├── mcp_auth.py       # MCPAuthMiddleware — X-Internal-Token auth for /tools
│       │   ├── mcp_client.py     # (alias: MultiServerMCPClient = GitHubRestClient)
│       │   ├── tool_gateway.py   # MCP client gateway, 5s timeout, fail-closed wrappers
│       │   ├── code_executor.py  # agent-facing tools: apply_patch, run_tests, read_logs
│       │   ├── repo_tools_server.py  # MCP server (SSE): parse_test_output, compute_risk_score
│       │   └── token_store.py    # per-run token store with redaction in repr
│       │
│       ├── execution/
│       │   └── e2b_sandbox.py    # E2B wrapper: create, reconnect, run, kill, repo slug validation
│       │
│       ├── services/
│       │   └── agent_service.py  # start run, stream events, resume; owns graph invocation
│       │
│       └── database/
│           ├── connection.py     # psycopg pool + PostgresSaver setup
│           └── models.py         # run metadata table (thread_id, issue_url, status, pr_url)
│
└── tests/
    ├── test_agents.py            # routing.py and risk logic, graph with mocked LLM
    ├── test_tools.py             # code_executor, test-output parsing, MCP wrappers
    ├── test_api.py               # endpoints, SSE stream, resume
    ├── test_mcp_tools.py         # MCP auth, gateway fail-closed, node integration, config
    └── test_config.py            # NoDecode parsing, CORS/allowed_repos validation, prod guards
```

## Quick Start

### 1. Environment Setup

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

Key variables:

- `GEMINI_API_KEY` / `GROK_API_KEY`: LLM credentials
- `E2B_API_KEY`: Sandbox code execution
- `GITHUB_TOKEN`: Pull request and repository access
- `DATABASE_URL`: PostgreSQL connection string
- `MCP_INTERNAL_TOKEN`: Secret token protecting `/tools` MCP endpoint (required in production)
- `ALLOWED_REPOS`: Comma-separated or JSON list of allowed repos (required in production; `"*"` allows all)
- `CORS_ORIGINS`: Comma-separated or JSON list of allowed CORS origins

### 2. Production Deployment (Heroku)

Set required config vars before deploying — the boot guard will crash the app if missing:

```bash
heroku config:set MCP_INTERNAL_TOKEN="<generate-with-python-secrets-token-urlsafe-32>"
heroku config:set ALLOWED_REPOS="owner/repo1,owner/repo2"  # or '["*"]' to allow all
heroku config:set ENV=production
heroku config:set DATABASE_URL="<postgres-connection-string>"
heroku config:set E2B_API_KEY="<e2b-key>"
heroku config:set GEMINI_API_KEY="<gemini-key>"  # or GROK_API_KEY
```

### 3. Run with Docker Compose

```bash
docker compose up --build
```

### 4. Local Development

Install dependencies using `uv` or `pip`:

```bash
uv sync
# or
pip install -e .
```

Start the FastAPI application:

```bash
uvicorn app.main:app --reload --port 8000
```

### 5. Running Tests

```bash
pytest
```

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/v1/runs` | Initialize an autonomous SWE run for a GitHub issue |
| `GET` | `/api/v1/runs/{id}/stream` | Connect to the Server-Sent Events (SSE) feed |
| `GET` | `/api/v1/runs/{id}/state` | Inspect current checkpoint and agent graph state |
| `POST` | `/api/v1/runs/{id}/resume` | Submit Human-in-the-Loop decision (approve / reject / feedback) |
| `GET` | `/health` | Health check endpoint |
| `GET/POST` | `/tools/mcp` | MCP SSE endpoint (requires `X-Internal-Token` header) |

## Agent Graph Flow

```
guardrail → supervisor → [parallel: issue_analysis, code_search, docs_lookup]
  → aggregate_research → supervisor → fix_test → verify → reviewer → hitl (human gate) → pr_agent → END
```

The `hitl` node interrupts before execution (`interrupt_before=["hitl"]`), requiring human approval before any Pull Request is opened.