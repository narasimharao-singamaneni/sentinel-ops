# Sentinel-Ops v2 — Architecture

**Audience:** developers. **Verified against the working tree 2026-12-20, post-`sentinel-ops-v11` archive.**

This file is the source of truth for the repo-level system: topology, modules,
contracts, decisions, review rules, deferred items, and the v3–v11 change
lineage. **Versioning note:** "v2" is the product release line (the LangGraph
rewrite of the v1 hand-rolled pipeline). `v3`–`v11` are OpenSpec *change IDs*
that amended v2 in place — they are not product versions. Full rationale,
probes, and rejected alternatives for v2 live in
`openspec/changes/archive/2026-12-11-sentinel-ops-v2/design.md`; later changes
carry their own `proposal.md` / `design.md` / `tasks.md` (v9 and v10 also
`triage.md`) under `openspec/changes/archive/`.

Where detail lives:

| Document | Covers |
|---|---|
| `README.md` | system map, quickstart, launch, certification overview |
| `USER_GUIDE.md` | operator walkthrough: scenarios A–D, operations/reconcile/retry, troubleshooting, port/env quick reference |
| `services/aiops-sentinel/README.md` | Sentinel API / config / CLI detail |
| `services/person-api/README.md`, `services/person-api/docs/api_specification.md` | person-api endpoints (README test count + env table are stale — §17) |
| `apps/openwindow/README.md` | dashboard + app endpoints |
| `openspec/specs/` | the six durable capability specs: `control-plane-auth`, `incident-dashboard`, `live-integration-tests`, `local-runtime`, `rca-pipeline`, `scale-certification` |
| `reports/certification-*.md` | certification evidence — 12 sections per run, 126 report files to date |

---

## 1. Overview

Sentinel-Ops is an end-to-end, no-mock AIOps loop on one machine. A real fault
in a real service (person-api, :8002) is reported up with its live OTel trace
identity, root-caused by a real local LLM (omlx at :8000) against a local
runbook knowledge base, surfaced on a real dashboard (openwindow, :8003) with
a measured ROI, and — once approved by a human — executed back through the
system as a real, audited remediation against the target service. Everything
runs locally: uv only, no Docker, and the LLM at `http://127.0.0.1:8000/v1` is
the only LLM in any verification path. The no-mock claim is **scoped in
writing** (decision D12): the integration suite and `certify.py` are mock-free
by construction (real subprocesses, real HTTP, real PostgreSQL, real LLM, real
checkpointer file, real MCP protocol); unit tests may inject deterministic
doubles, but only via protocol/constructor/settings injection — never
`unittest.mock.patch` of internals.

Three services carry the loop. **person-api** (`services/person-api/`, FastAPI)
is the instrumented reference target: a worker CRUD service with a concurrency
limiter, engine-wide DB query timeout guard, pool/cache telemetry, a
token-gated remediation endpoint, and a 5xx-only Sentinel error reporter.
**aiops-sentinel** (`services/aiops-sentinel/`, FastAPI + LangGraph + MCP) is
the engine: ingest → correlate + FTS5 runbook retrieval → structured-LLM RCA
with verified citations → a deterministic policy gate (AUTO /
APPROVAL_REQUIRED / MANUAL_REVIEW) → durable operation records → HITL approval
via LangGraph `interrupt()` + SQLite checkpointing → whitelisted execution →
ROI write-back. **openwindow** (`apps/openwindow/`, Django) is the incident
store and Control Desk: ingest with duplicate absorption, the approval queue
(the sole decision surface), reconciliation/decision/execution history, and
server-side proxies that keep the browser same-origin. A shared control-plane
secret (`SENTINEL_CONTROL_TOKEN`, v4) fronts every mutating endpoint across all
three services; read-only GETs stay open on loopback.

The system is a **localhost reference system**: every bind is explicit
loopback, auth is the shared control token plus loopback binds (no per-caller
identity), openwindow defaults to SQLite with a hardcoded dev `SECRET_KEY`,
person-api's schema is manual DDL (no Alembic anywhere in the repo), and all
gating is local — `scripts/run_all_tests.py` (5 suites) and `scripts/certify.py`
(12-section end-gate). There is **no CI of any kind** (deferred finding, §15).
Change history is preserved not in git (4 commits; the whole v2–v11 body landed
in one) but in `openspec/changes/archive/` — twelve archived changes from the
v1-era builds through `sentinel-ops-v11`. Zero active changes remain; the six
capability specs in `openspec/specs/` are the durable contract surface.

---

## 2. Technologies Used

| Technology | Purpose | Notes |
|---|---|---|
| Python 3.12 | runtime | `.python-version`; `requires-python = ">=3.12"` |
| uv | env + lock + runner | single workspace root `pyproject.toml`, single `uv.lock`, single `.venv`; `default-groups = ["sentinel-v2"]`; no Docker anywhere |
| FastAPI (lock 0.141.1) | person-api + sentinel HTTP services | sentinel also mounts the MCP app |
| uvicorn[standard] (0.52.1) | ASGI server | openwindow runs Django's `runserver --noreload` instead |
| LangGraph (==1.2.25) | sentinel's state machine | pinned; durable checkpoints, `interrupt()` HITL; lockstep pinning rule (§10) |
| langgraph-checkpoint-sqlite (==3.1.3) | checkpointer | floor ≥3.1.2 clears GHSA-6hmw-9432-67qq / CVE-2026-115883 (§10) |
| mcp (==2.3.0) | tool surface | streamable-HTTP server + in-process client; exact pin, SDK moves fast |
| Pydantic / pydantic-settings (2.13.4 / 2.15.0) | schemas + config | all wire/state models; `Settings(BaseSettings)` per service |
| SQLAlchemy (2.0.51) + asyncpg (0.31.0) | person-api ORM/driver | async engine; PG `statement_timeout` via `server_settings` |
| aiosqlite (0.22.1) | sentinel store + openwindow SQLite option | sentinel state file in WAL mode |
| Django (>=5,<6) + pytest-django | openwindow | ORM, migrations, CSRF middleware, templates |
| aiocache (0.12.3) | person-api cache | `SimpleMemoryCache` + `JsonSerializer`; active-worker GET-by-id only |
| httpx (0.28.1) | all outbound HTTP | sentinel's shared client, openwindow's proxies, person-api's reporter; `MockTransport` is the unit-test seam |
| OpenTelemetry (1.44.0, instrumentation-fastapi 0.65b0) | person-api tracing | real span ids in logs/reports; sentinel deliberately untraced (D13) |
| SQLite FTS5 (host sqlite 3.51) | sentinel RAG | `porter unicode61` tokenizer, `bm25()` ranking |
| PostgreSQL 16 (Homebrew `postgresql@16` reference) | person-api store | `person_api` DB, 200K-row `workers` table after the loader |
| omlx (operator-run) | LLM server | OpenAI-compatible at :8000; one large chat model resident at a time |
| pytest 8.4.2 + pytest-asyncio 0.26.0 | test runner | `asyncio_mode=auto` per member `pytest.ini` |

---

## 3. System Architecture

### 3.1 Topology

Three services on one machine, one local LLM server, two stores. Every bind is
explicit loopback (`127.0.0.1`).

```mermaid
graph LR
  subgraph box ["one machine — loopback binds only"]
    LLM["LLM server :8000<br/>OpenAI-compatible (omlx)<br/>model = Settings default (SENTINEL_QWEN_MODEL)"]
    PA["person-api :8002<br/>FastAPI + OTel<br/>error reporter (5xx only)<br/>telemetry + remediation"]
    SENT["aiops-sentinel :8001<br/>FastAPI + LangGraph + MCP<br/>policy gate · RAG · operation records"]
    OW["openwindow :8003<br/>Django incident dashboard<br/>approval queue · decision proxy"]
    PG[("PostgreSQL :5432<br/>person_api DB")]
    SQL[("sentinel.sqlite (WAL)<br/>checkpoints · rag · approvals<br/>operations · attempts")]
  end
  EXT["External MCP hosts<br/>(Claude Desktop/Code, Cursor…)"]

  PA -->|"5xx events: POST /api/v1/analyze<br/>(fire-and-forget, real trace_id, Bearer if configured)"| SENT
  PA <--> PG
  SENT -->|"RCA calls (raw JSON, in-band schema)"| LLM
  SENT -->|"ingest: POST /api/v1/incidents<br/>status → EXECUTED · ROI write-back<br/>(all Bearer-tokened machine calls)"| OW
  OW -->|"decision proxy: POST /api/v1/execute<br/>(server-side httpx — browser stays same-origin)"| SENT
  SENT -->|"remediation: POST /api/v1/remediation/{action}<br/>+ telemetry reads (Bearer control token)"| PA
  SENT --- SQL
  EXT -->|"streamable HTTP: /mcp<br/>(localhost-only — 421 on foreign Host)"| SENT
```

**The arrow directions are the corrected data flow** (v2 fixed an inverted
pair from the original plan): **openwindow → sentinel for execute** (the
approver decides in the dashboard; the dashboard proxies the decision
server-side), and **sentinel → openwindow for status and ROI** (the graph's
execute node is the sole writer of incident status; finalize writes ROI back
with a status check). Sentinel → person-api carries both the remediation POST
and the telemetry reads that reconcile handlers use as evidence.

The v4 control plane rides every mutating edge: all three services read the
same `SENTINEL_CONTROL_TOKEN` env var; mutators present it as
`Authorization: Bearer`, an unconfigured server-side token fails closed with
503 (naming the env var), and a bad caller credential gets 401. The launcher
generates the token per launch (`secrets.token_urlsafe(32)`) and exports it —
never printed, never on a command line.

### 3.2 Sentinel route table (matches `services/aiops-sentinel/aiops_sentinel/api.py`)

| # | Method | Path | Auth | Role |
|---|--------|------|------|------|
| 1 | GET | `/health` | open | readiness (reports `operations_unknown`, `mcp_mounted`) |
| 2 | POST | `/api/v1/analyze` | Bearer | ingest an error event → graph run inline (request payload **contract-frozen**, §12.1); terminal passthrough or `APPROVAL_REQUIRED` pause |
| 3 | GET | `/api/v1/executions` | open | attempt records — v1 field set **frozen** (§12.2) + additive fields |
| 4 | GET | `/api/v1/operations` | open | operation list summaries (newest first) |
| 5 | GET | `/api/v1/operations/{operation_id}` | open | one operation's detail (attempts, approval ref, evidence, reconcile); 404 unknown |
| 6 | POST | `/api/v1/operations/{operation_id}/reconcile` | Bearer | operator-initiated reconcile — `UNKNOWN` only; 404 / 409 non-UNKNOWN |
| 7 | POST | `/api/v1/operations/{operation_id}/retry` | Bearer | operator-initiated retry — `FAILED`, or `UNKNOWN` with a stored `not_applied` verdict; TTL-agnostic |
| 8 | GET | `/api/v1/approvals` | open | approvals — `?status=` comma list (default `PENDING`), `created_at` asc (the dashboard queue reads this) |
| 9 | POST | `/api/v1/approvals/{thread_id}/acknowledge` | Bearer | operator takeover — recorded, never executes |
| 10 | POST | `/api/v1/execute` | Bearer | the **sole writer of approval decisions** (claim UPDATE) + graph resume |
| 11 | POST | `/api/v1/rag/reindex` | open | forced wholesale corpus rebuild |
| 12 | mount | `/` (endpoint lands at `/mcp`) | Host-checked | MCP streamable-HTTP app (SDK default path on the inner app; 421 on a non-localhost `Host`) |

`/api/v1/execute` is the approve/reject decision endpoint. Six outcomes:
`EXECUTED`, `REJECTED`, `EXPIRED`, `ALREADY_DECIDED`, `NOT_FOUND`,
`IN_PROGRESS`. The endpoint claims the decision (`PENDING →
APPROVED/REJECTED WHERE expires_at > now`) **before** resuming the graph —
resume only carries the same value in; it never writes the decision. The
execute enum deliberately omits `FAILED`/`UNKNOWN`: the outcome truth rides
`operation_status` (documented judgment at `api.py:1239-1261`).

**Auth posture** (`require_control_token`): unconfigured → 503 *before* body
validation; missing/mismatched/malformed credential → 401;
`hmac.compare_digest`; lowercase `bearer` accepted. Read GETs never require a
token. **Error posture is never-5xx by construction**: malformed body → 422,
bad timestamp → 400, lifecycle outcomes ride 200; a global unhandled-Exception
handler (`api.py:200-233`) returns structured 500 JSON `{detail, request_id}`
with the traceback logged server-side only.

### 3.3 Openwindow routes Sentinel calls (matches `apps/openwindow/openwindow/incidents/urls.py`)

| Route | Caller | Contract |
|-------|--------|----------|
| `POST /api/v1/incidents` | `policy_gate` (ingest, best-effort, once per thread ever — v3 replay guard) | shape + length + non-finite gates → 400 naming the field (never-500 on any engine, v6/v9/v10); 10-min dedupe on `(root_cause, target_resource)` under a process lock inside a transaction; absorb branch writes a `DuplicateHit` ledger row and answers 201 with the existing id + `"duplicate": true` |
| `POST /api/v1/incidents/{id}/status` | `execute_remediation` | guarded status write — Sentinel's execute node is the sole writer; only `{"status":"EXECUTED"}` is legal; idempotent 200 when already EXECUTED; serialized under `_STATUS_LOCK` + `select_for_update()` (v9 m21) |
| `POST /api/v1/incidents/{id}/roi` | `finalize` | status-checked write-back: one retry on 5xx/transport, then a structured log + `writeback_status: "failed"` — never a 5xx of its own |

The dashboard's proxy views (`dashboard/approvals/`, `.../decision/`,
`.../acknowledge/`, `dashboard/decisions/`, `dashboard/operations/`,
`dashboard/operations/history/`, `.../reconcile/`, `.../retry/`) keep the
browser same-origin: every Sentinel call happens server-side via httpx.
Browser-originated proxies are CSRF-protected (v4 — `CsrfViewMiddleware` is
the only middleware); machine routes stay `@csrf_exempt`. Outbound identifiers
are regex-validated before egress (`THREAD_ID_RE = ^incident-[0-9a-f]{16}-[0-9a-f]{8}$`,
`OPERATION_ID_RE = ^op-[0-9a-f]{32}$` — v4 path-injection fix). The decision
proxy always answers 200 with `{ok, status, message}`; poll feeds answer
**502 `{"unavailable": true}` rather than faking an empty section**.

### 3.4 Graph topology (matches `aiops_sentinel/graph/workflow.py`)

Five nodes, conditional routing off the policy gate. Two entry modes share the
graph: `/api/v1/analyze` invokes from the start; `/api/v1/execute` resumes an
interrupted thread. `DURABILITY = "sync"` is a module constant used at every
invocation site (D4).

```mermaid
graph TD
  START([START — incident event]) --> N1
  N1["1. correlate_and_retrieve<br/>fingerprint + dedupe window · FTS5 runbook retrieval<br/>distinct signatures/services (real ROI inputs)"] --> N2
  N2["2. diagnose_rca<br/>complete_structured(LLMRCAOutput) → RCAResult.from_llm<br/>unconstrained completion · in-band schema · 1 repair retry · fallback on failure<br/>build_dry_run when action ≠ manual_review — payload frozen downstream"] --> N3
  N3{"3. policy_gate<br/>pure until interrupt (D8 decision table)"}
  N3 -->|AUTO| N4
  N3 -->|APPROVAL_REQUIRED| INT["interrupt(ApprovalInterruptPayload,<br/>response_schema=ApprovalDecision)<br/>approval row PENDING + TTL · operation row<br/>best-effort openwindow ingest (once per thread, v3)"]
  INT -.->|"operator decides in dashboard →<br/>openwindow proxy → POST /api/v1/execute"| RZ["resume value: ApprovalDecision<br/>(validated against response_schema BEFORE commit)"]
  RZ --> N3b{"approved?"}
  N3b -->|approved| N4
  N3b -->|"rejected / expired"| N5
  N3 -->|MANUAL_REVIEW| N5
  N4["4. execute_remediation<br/>MCP execute_remediation via in-process Client<br/>(server-side approval re-validation · operation record D14)<br/>openwindow status → EXECUTED"] --> N5
  N5["5. finalize<br/>ROI compute (agent time from received_at, v3)<br/>status-checked /roi write-back<br/>return terminal state"] --> ENDF([END])
```

On resume the gate **re-executes from the top** (documented LangGraph
behavior) but only READS the claimed approval row — it never re-decides
(§14). An unclaimed resume lands a defensive EXPIRED transition.

### 3.5 person-api middleware chain (matches `services/person-api/app/main.py`)

`FastAPIInstrumentor.instrument_app(app)` wraps the assembled app, so the
server span is outermost — even limiter-rejected 503s carry a trace identity.
Inside it, middleware are raw ASGI classes (Starlette applies in reverse-add
order); outermost → innermost request path:

```mermaid
graph LR
  REQ[Request] --> LOG["StructuredRequestLogging<br/>(one 8-field JSON line)"]
  LOG --> RID["RequestId<br/>(X-Request-ID honored/echoed)"]
  RID --> ERR["SentinelErrorReporter<br/>(5xx capture + fire-and-forget)"]
  ERR --> CONC["ConcurrencyLimiter<br/>(semaphore, MAX_CONCURRENT=10)"]
  CONC --> OT["OtelStatus<br/>(4xx/5xx → span ERROR)"]
  OT --> ROUTES[Routes]
```

Order rationale (comments at `main.py:51-57`): the error reporter sits
*inside* request-id so it can read `scope["state"]["request_id"]`, and
*outside* the limiter so it sees limiter-rejected 503s. There is no CORS
middleware — deliberate: all consumers are same-origin or server-side httpx.

### 3.6 Repository tree

```text
sentinel-ops/
├── pyproject.toml / uv.lock     # single uv workspace root; sentinel-v2 dep group; openwindow package discovery
├── main.py                      # 9-line uv-init stub — not an entry point
├── .python-version              # 3.12
├── README.md / USER_GUIDE.md / LICENSE (MIT)
├── apps/openwindow/             # Django incident store + dashboard (:8003)
│   ├── manage.py                # THE entry point (settings: openwindow.config.django_settings)
│   ├── openwindow/              # config/ · incidents/ (models, urls, views, migrations, management, templatetags) · templates/
│   └── tests/                   # pytest-django suite (158 test functions)
├── services/
│   ├── person-api/              # instrumented target service (:8002) — app/ package, main.py, tests/, docs/
│   └── aiops-sentinel/          # the AIOps engine (:8001) — aiops_sentinel/ package, tests/, state/
├── chaos/                       # chaos harness — 7 scenarios against person-api (17 tests)
├── integration/                 # no-mock live E2E suite (23 tests) — spawns real services + PG + LLM
├── scripts/                     # run_all_tests.py · certify.py · launch/kill_sentinel_ops.sh · load_workers.py · bench_latency.py · test_run_all_tests.py
├── docs/dev/architecture.md     # this file
├── reports/                     # certification-<ts>.md evidence (126 files) + baseline.md + latency reports
└── openspec/                    # spec-driven change management — specs/ (6 capabilities) + changes/archive/ (12 changes)
```

Packaging convention: sentinel's package is `aiops_sentinel/` (flat nested,
matching openwindow's `openwindow/`); person-api keeps its historical `app/`
package — with exactly one `app/` in the repo, the v1 hazard (two different
`app/` packages ambiguous on one test path) is gone. There is **no
`src/` layout and no per-service `pyproject.toml`**: the root workspace
installs `openwindow` via setuptools package discovery; sentinel and person-api
ride on each member's `pytest.ini` `pythonpath` (tests only work from the
service root).

---

## 4. Modules

### 4.1 person-api — the instrumented target (`services/person-api/`)

A FastAPI CRUD service for corporate workers (target scale: 50K active +
150K inactive, 10 concurrent requests, PostgreSQL) that doubles as the
system's reference target: it reports its own 5xx events up to Sentinel,
exposes read-only telemetry, and accepts token-gated remediation.

```text
services/person-api/
├── main.py                  # standalone uvicorn entry (:8080, reload) — the launcher overrides the port to :8002
├── app/
│   ├── main.py              # app factory + middleware stack + routers (no CORS — deliberate)
│   ├── config.py            # Settings(BaseSettings) — .env + SENTINEL-less env knobs (§7.2)
│   ├── database.py          # async engine (pool_size=MAX_CONCURRENT, PG statement_timeout) + get_session
│   ├── models.py            # Worker — text-UUID PK, status/name/timestamps, 2 indexes
│   ├── schemas.py           # 5 Pydantic models
│   ├── workers.py           # create_worker_router() factory — active/inactive isolation is structural
│   ├── cache.py             # aiocache SimpleMemoryCache + tracked-key hit/miss/entries bookkeeping
│   ├── middleware.py        # ConcurrencyLimiter + reset_semaphore + concurrency_in_use()
│   ├── telemetry.py         # /api/v1/telemetry/{pool,cache}
│   ├── remediation.py       # /api/v1/remediation/{action} + control-token gate + counters
│   ├── error_reporter.py    # SentinelErrorReporterMiddleware — the bridge to aiops-sentinel
│   ├── otel.py              # tracer config; test-mode in-memory exporter; bounded production fallback
│   ├── otel_middleware.py   # 4xx/5xx → span status ERROR
│   ├── http_middleware.py   # RequestId + 8-field structured JSON request logging
│   ├── test_routes.py       # /test/* fault injection — router is None outside test mode
│   └── core/logging.py      # OtelJsonFormatter (trace_id/span_id in every record)
└── tests/                   # 18 files, 113 test functions / 128 collected
```

Behavior pins worth knowing before touching this module:

- **Concurrency limiter** (`middleware.py`) — raw ASGI (no `BaseHTTPMiddleware`;
  cancel-scope crashes), module-global `asyncio.Semaphore(MAX_CONCURRENT=10)`,
  acquire wrapped in `wait_for(SEMAPHORE_TIMEOUT=3.0)` → 503 on timeout.
  `SKIP_PATHS` (health, docs, telemetry) bypasses it. The semaphore object is
  captured once per request so a `reset_pool` swap can't mismatch release.
  `concurrency_in_use()` (v11 m-2) **owns** the `_semaphore._value` reach —
  telemetry delegates to it; no other module touches the private (§7.4).
- **Cache** — only the active-worker GET-by-id path is cached
  (`worker:{status}:{id}`, TTL `CACHE_TTL=600`). PUT/DELETE **commit in-body
  before invalidating** (v10 D2): if invalidation rode the session teardown
  commit, a reader in the invalidate→commit window would repopulate the cache
  with the pre-mutation row under READ COMMITTED. 404 lookups deliberately do
  not count as cache misses.
- **Error reporter** (`error_reporter.py`) — reports only requests finishing
  ≥500 or raising unhandled; 4xx never. Buffers ≤2048 bytes of 5xx body,
  fires `POST {SENTINEL_URL}/api/v1/analyze` as a tracked background task
  (30s timeout, no retries, everything swallowed), presents the Bearer token
  when configured, reads trace ids off the live OTel span (the instrumentor
  span is outermost, so even limiter 503s have one). `SENTINEL_URL` unset =
  **zero outbound connections**.
- **Remediation** (`remediation.py`) — whitelist `("flush_cache", "reset_pool")`;
  `require_control_token` runs as a route dependency **before** the whitelist
  check (unauthenticated callers never learn the whitelist): unconfigured
  token → 503 naming the env var; bad credential → 401 (`hmac.compare_digest`
  over UTF-8 bytes — non-ASCII str would TypeError into a 500, and the
  never-5xx posture forbids it). Handler errors → 500 with the counter
  **unbumped**, so Sentinel records UNKNOWN and reconcile proves
  non-application. `flush_count`/`reset_count` counters exist because idle
  telemetry can't prove a mutation happened.
- **Test mode** — `OTEL_TEST_MODE=1` (or `TESTING=true`) gates `is_test_mode()`;
  outside it the `/test/*` router is `None` and never mounts (404s).
- **No Alembic** — schema is manual DDL from the README (§5.1).

Tests (zero-mock by rule): doubles enter via the `cache_ops=` constructor
seam, settings monkeypatch, or real servers. `control_client` fixture is the
v4-authorized caller surface; the reporter suite runs a **real uvicorn
receiver app** on loopback; the db-timeout suite spawns a real uvicorn
subprocess against real PostgreSQL (`skipif` unreachable).

### 4.2 aiops-sentinel — the engine (`services/aiops-sentinel/`)

FastAPI + LangGraph + MCP. The RCA engine: ingest → correlate + FTS5
retrieval → structured-LLM diagnosis → policy gate → durable operation →
HITL interrupt → whitelisted execution → ROI.

```text
services/aiops-sentinel/
├── aiops_sentinel/
│   ├── config.py            # Settings (env_prefix SENTINEL_) — the ONLY home of the model id (§7.1)
│   ├── api.py               # FastAPI app — the 12 routes (§3.2), lifespan (preflight, index build, retention prune, crash sweep), never-5xx
│   ├── graph/               # state.py (GraphState + wire schemas) · nodes.py (the five nodes) · workflow.py (assembly, DURABILITY="sync")
│   ├── llm/                 # client.py (StructuredLLM protocol + QwenStructuredLLM) · preflight.py (model-served check)
│   ├── rag/                 # index.py (chunking, FTS5, retrieval, citation validation, Embedder protocol) · runbooks/
│   ├── tools/               # registry.py (ToolDef) · handlers.py (the 6 tools + whitelist) · mcp_adapter.py · models.py
│   ├── store/               # db.py (WAL, plain DDL) · approvals.py · operations.py (guarded transitions, sweep, reconcile)
│   ├── policy.py            # the D8 decision table (pure)
│   ├── roi.py               # D10 computation + status-checked write-back; derives the lifecycle `outcome`
│   ├── approval_sweep.py    # expired-approval settlement: PENDING→EXPIRED + resuming parked threads
│   └── cli.py               # python -m aiops_sentinel (analyze/approvals/acknowledge/reconcile/retry/reindex/preflight)
├── state/                   # sentinel.sqlite (gitignored, WAL)
└── tests/                   # 291 passing
```

Behavior pins:

- **The LLM path is one function**: `complete_structured(LLMRCAOutput)` —
  an unconstrained chat completion (no `response_format`: the reference
  server's constrained-decoding path degenerates on real-size prompts)
  with the target JSON Schema delivered **in band** as a prepended system
  message; the first complete JSON object is extracted from the raw
  content and Pydantic validation is the sole structural guarantee, with
  exactly one repair retry (`LLM_REPAIR_RETRIES=1`) and server-owned fields
  (`verified`, `fallback`) absent from the schema the model fills.
  `LLMUnavailable` is the wrapper's only exception; failure rides the RCA
  fallback, never a 5xx (D7). `scripts/check_llm.py` is the live probe for
  this boundary (exit 0 healthy / 1 degenerate / 2 unreachable / 3 env).
- **Citation validation halves confidence** per failed citation (D5) — which
  is why `CONFIDENCE_AUTO_THRESHOLD` must be > 0.5: the boot validator
  refuses to start otherwise (v5 M3, §7.1).
- **The tool registry** defines each capability once (Pydantic in/out +
  handler + `risk_class` ∈ {none, low, high} + `requires_approval` +
  `side_effects` metadata). Six tools, two consumers (graph via the SDK's
  in-process client, external hosts via the `/mcp` mount):
  `get_trace_context`, `get_service_telemetry`, `query_runbook`,
  `list_recent_incidents`, `build_dry_run` (reads) and `execute_remediation`
  (the sole mutator — attempts are written inside its operation transaction;
  a second audit writer is rejected by design, D6).
- **The v11 timeout chain** (M-1, §7.4): the shared httpx client is
  constructed with an explicit `HTTP_CLIENT_TIMEOUT_SECONDS=15.0`; the D14
  side-effect budget `wait_for(TOOL_TIMEOUT_SECONDS=10.0)` wraps the call, so
  the budget always fires first. `except httpx.TimeoutException` → operation
  `UNKNOWN` with reconcile wording that names the **budget** knob, never the
  client timeout; 5xx → `UNKNOWN` ("may have landed"); connect errors →
  `FAILED`. Never a blind retry, never a timer (D14).
- **Startup sweeps** (lifespan): retention prunes (`EXECUTION_RETENTION_DAYS=30`
  on the three app tables, `THREAD_RETENTION_DAYS=7` on checkpoint threads —
  settled only, never a PENDING thread), crash sweep `EXECUTING → UNKNOWN`,
  model-served preflight (a wrong pin is a loud boot failure, D1), and the
  **approval sweep** (`APPROVAL_SWEEP_INTERVAL_SECONDS`, default 60; `≤ 0`
  disables the periodic task, never the boot pass): one pass settles expired
  PENDING approvals and recovers settled-but-parked threads (the graph resumes
  through the gate's defensive path — the sweep never decides, the row does),
  so no incident ages as a zombie approval. Per-row failures are contained;
  the loop's catch-all means a sweep fault never blocks boot or the app.
- **Ingest to openwindow lives in `policy_gate`** — best-effort, once per
  thread ever (v3 replay guard); a dashboard outage never blocks the gate.

### 4.3 openwindow — incident store + Control Desk (`apps/openwindow/`)

Django app, single settings module (`openwindow.config.django_settings`),
entry point `manage.py` (the launcher runs `runserver 127.0.0.1:8003
--noreload`). One self-contained dashboard template (inline CSS/JS, no
external assets), one `incidents` app, `CsrfViewMiddleware` as the only
middleware.

- **Models** — `Incident` (root cause, confidence 0–1, citations,
  dry-run payload, status ∈ {NEW, EXECUTED}, target, raw_log, v2-shaped
  roi JSON, policy_mode/policy_reason documented-domain passthrough) and
  `DuplicateHit` — the v6 append-only absorption ledger (one row per
  absorbed duplicate, written **before** the duplicate response; the
  dashboard's "duplicates" chip counts this table). §5.3.
- **Ingest** (`POST /api/v1/incidents`) — never-500 on any engine: shape
  gate → non-finite guard (v10 M1, `json.dumps(allow_nan=False)` per field)
  → length gate read from the model's own `max_length` metadata → 10-minute
  idempotency on `(root_cause, target_resource)` under a module lock inside
  `transaction.atomic()`. Duplicate → ledger row + 201 with the existing ids
  and `"duplicate": true` — never a phantom status.
- **Guarded status writer** (`POST /api/v1/incidents/{id}/status`) — the
  sole status-write path; only `{"status":"EXECUTED"}` is legal; serialized
  under `_STATUS_LOCK` + `select_for_update()` (v9 m21 — process lock for
  SQLite's lock-upgrade problem, row lock for Postgres); idempotent 200 when
  already EXECUTED.
- **Proxy layer** — every dashboard Sentinel call is server-side httpx
  (§3.3): Bearer on mutators, CSRF on browser routes, outbound identifiers
  regex-validated before egress, poll failures answer **502
  `{"unavailable": true}` rather than faking an empty section**, decision
  posts always answer 200 `{ok, status, message}` with synthesized
  `UNREACHABLE`/`REFUSED`/`MALFORMED` outcomes. No mapping outcome writes
  incident status — only Sentinel's execute node does.
- **Dashboard** — one page: KPI chips, approval queue, reconciliation
  drawer, decision-history and execution-history drawers, incidents table
  rendered server-side then re-rendered by JS (`POLL_MS = 10000`). Raw log
  is fetched on demand per incident (v8 D1 — the poll never carries it).
  `prune_raw_logs --days N` management command: opt-in retention, NULLs
  `raw_log` (never deletes rows); unset config + no flag → inert, exit 0.
- **ROI card semantics** (approval-expiry-settlement) — the card tells the
  incident's lifecycle story, not just numbers: an `outcome` of
  `expired`/`rejected`/`manual_review`/`not_executed` replaces the
  time-saved headline with the outcome line (agent time stays visible —
  the analysis was real; the savings headline would celebrate phantom
  minutes); a roi **without** an `outcome` key is a legacy executed row and
  keeps the headline; no-roi + `policy_mode=APPROVAL_REQUIRED` + not
  executed renders "pending approval — no decision yet" instead of the
  "unavailable" fallback; roi-less non-pending keeps "unavailable". The
  cumulative time-saved chip (`_total_time_saved`) sums executed outcomes
  and outcome-absent legacy rows only — non-executed outcomes contribute 0.
  Both renderers (server-side partial + JS poll re-render) mirror the same
  branch matrix so polling never overwrites an honest card.
- **Single-process assumption** — `_INGEST_LOCK`/`_STATUS_LOCK` are process
  locks and everything runs `--noreload`; the multi-worker trigger is
  documented in v6's design D3 (§15).

Tests: 158 functions, pytest-django; Sentinel is doubled **only** via the
`SENTINEL_HTTP_TRANSPORT` setting seam (`httpx.MockTransport` injected by
`@override_settings`) — the zero-mock rule's sanctioned pattern (D12).

### 4.4 chaos (`chaos/`)

17 tests in one file against a 7-scenario harness (`harness.py`):
`db_latency`, `pool_exhaustion`, `slow_unindexed_search`, `cache_staleness`
(with a real DB mutation), `retry_storm`, `dependency_timeout`,
`db_timeout`. Each scenario returns `{scenario, success, status_codes,
expected_signals, message}` — and `expected_signals` is a **declaration
contract** the tests validate against a real `InMemorySpanExporter`: a
telemetry claim that didn't actually happen fails (v7 M8 killed the
fabricated-signals era). Positive/negative pairs per scenario, plus the
live 504-without-concurrency-leak test.

### 4.5 integration (`integration/`)

23 tests, mock-free by construction: real subprocesses (person-api :8002,
sentinel :8001, openwindow :8003 with a unique temp DB migrated per session
and dropped on teardown), real PostgreSQL, real SQLite state file, real LLM
at `127.0.0.1:8000/v1`. The model is never pinned by the harness —
Sentinel's Settings default is the single source (D1); preflight skips
cleanly, naming missing PG/LLM addresses. `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1`
forces the approval path for determinism. Coverage: boot/wiring, scenario A
(db-delay 504), scenario B (503 storm → approvals), approve→EXECUTED,
duplicate absorption, ingest contract (incl. the v10 M1 Postgres-leg
rejections), ROI backfill, dashboard reads, raw-log retention.

### 4.6 scripts (`scripts/`)

- **`run_all_tests.py`** — the master gate: 5 suites (person-api,
  aiops-sentinel, openwindow, chaos, integration) run sequentially with
  per-suite deadlines; each child spawns in its own session and is killed at
  the process-group level (`os.killpg`) on deadline (v7 M7), so a hung child
  never orphans ports 8001–8003; SIGINT/SIGTERM on the runner cascades the
  group kill and exits non-zero (v10 M4). `test_run_all_tests.py` pins that
  the timeout is actually enforceable.
- **`certify.py`** — the 12-section end-gate (§9.3); writes
  `reports/certification-<UTC stamp>.md`; exit 0/1 is the verdict.
- **`launch_sentinel_ops.sh`** — start order: **migrate openwindow first**
  (abort on error — a fresh checkout that 500s was v3's origin story), then
  person-api :8002, sentinel :8001, openwindow :8003. Generates
  `SENTINEL_CONTROL_TOKEN` via `secrets.token_urlsafe(32)` if unset and
  exports it — never printed, never on a command line. An occupied port is
  only claimed if the holder answers the expected health endpoint with
  matching identity (v9 m30); INT/TERM mid-launch rolls back exactly this
  run's services (v10 M5). Banner only after all three are ready.
- **`kill_sentinel_ops.sh`** — TERM by pidfile → KILL escalation, pkill
  fallbacks per port, verifies 8001–8003 free.
- **`load_workers.py`** — exactly 50,000 active + 150,000 inactive workers
  into `localhost:5432/person_api`; truncate + 5,000/chunk bulk insert,
  post-load self-check, idempotent.
- **`bench_latency.py`** — raw-asyncio HTTP/1.1 keep-alive client
  (deliberately not httpx — the measurement must not share the app's HTTP
  stack), 3 query types × concurrency 1/10 × 200 requests, 20 warmup
  excluded; SLO gate on warm p99 at both levels; writes
  `reports/latency-<ts>.json/.md`.

---

## 5. Data models and stores

Three stores, three owners. Nothing crosses a boundary: Sentinel never
touches PostgreSQL; openwindow never reads Sentinel's SQLite; person-api
owns `workers` outright.

### 5.1 person-api — `workers` (PostgreSQL, manual DDL)

**No Alembic anywhere in the repo.** Production DDL is manual SQL from
`services/person-api/README.md` (`CREATE TABLE workers` + both indexes);
tests recreate the table with raw SQL in conftest. Schema evolution is a
human procedure — recorded as an operational risk, not automated.

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | Python-side `uuid4` default — text UUID for PG/SQLite parity |
| `name` | `String(255)` | NOT NULL |
| `status` | `String(20)` | NOT NULL, `server_default "active"`; app-level validation, no DB enum |
| `created_at` / `updated_at` | timestamptz | `server_default now()`, `onupdate` on the latter |

Indexes: `idx_workers_status`, `idx_workers_name`. Engine posture:
`pool_size = MAX_CONCURRENT`, `max_overflow = 5`, `pool_pre_ping`, and —
only for `postgresql` URLs — `server_settings={"statement_timeout": ms}`
engine-wide from `DB_QUERY_TIMEOUT` (the guard behind the real 504s in
scenario A).

### 5.2 aiops-sentinel — one SQLite file (`state/sentinel.sqlite`, WAL)

The single file holds every piece of Sentinel's durable state — and is
therefore the single backup story (one `cp` before a demo):

| Table group | Owner | Contents |
|---|---|---|
| checkpoint tables | `AsyncSqliteSaver` | LangGraph checkpoints — strict-msgpack serde injected at the constructor (§10) |
| `rag_docs` | RAG index | corpus provenance (source path, content hash) |
| `rag_chunks` | RAG index | FTS5 virtual table over markdown-section chunks, `porter unicode61`, `bm25()` ranking |
| `approval_requests` | D9 | lifecycle PENDING → APPROVED / REJECTED / EXPIRED / ACKNOWLEDGED, plus synthesized AUTO_APPROVED; the approval sweep settles expired PENDING rows (→ EXPIRED) and resumes their parked threads — it never decides, the row does (approval-expiry-settlement) |
| `operations` | D14 | immutable action definition + authorizing approval ref + evidence + unique `idempotency_key` + lifecycle |
| `execution_attempts` | D14 | one row per actual handler invocation |

Retention prunes at startup: `SENTINEL_EXECUTION_RETENTION_DAYS` (30) on the
three app tables; `SENTINEL_THREAD_RETENTION_DAYS` (7) on checkpoint threads
— settled rows only, **never a PENDING thread** (and strictly after
`saver.setup()`, because `adelete_thread` doesn't self-`setup()` on a fresh
database — langgraph#8549). All paths anchor to the service root, never the
CWD (v9 m15, §7.4).

### 5.3 openwindow — `Incident` + `DuplicateHit` (SQLite default, PostgreSQL optional)

`DJANGO_DB_URL` (postgres://) selects PostgreSQL; otherwise SQLite at
`DJANGO_DB` or the package-root default. Migrations:

| Migration | Does |
|---|---|
| `0001_initial` | Incident with the 4-status vocabulary (NEW/APPROVED/EXECUTED/DUPLICATE_IGNORED) + `idx_inc_status_created` + `idx_inc_dedup(root_cause, target_resource)` |
| `0002` | blank=True on JSON fields, confidence validators, blank status |
| `0003` | adds `raw_log` + `roi`. **Edited in v9 m25** — help_text/comment-only, swapping the stale v1 ROI key list for the v2 `RoiReport` keys, mirrored byte-identically into `models.py` so `makemigrations --check` stays clean. The "applied-migration 0003 edit" is recorded as an accepted deferred finding (v11 m-1, §15) |
| `0004` | v3: `policy_mode` (3 choices, null) + `policy_reason` |
| `0005` | v6: creates `DuplicateHit`, drops `idx_inc_dedup`, narrows status choices to NEW/EXECUTED, adds `idx_inc_target_created` (the dedup-narrowing index) + the FK |

The status vocabulary shrank from four to two on purpose (v6 M4): decisions
live on Sentinel's approval row, duplicates are ledger rows — the incident
table never carries a phantom decision state. `raw_log` retention is the
opt-in `prune_raw_logs` command (§4.3); NULLs, never deletes rows.

---

## 6. Interfaces: the MCP surface and the target-service contract

### 6.1 MCP tool surface (`/mcp`)

Sentinel's tools are served two ways from one definition (D6): the graph
consumes them through the SDK's **in-process client**, and external MCP
hosts (Claude Desktop/Code, Cursor…) through the **streamable-HTTP mount**
at `/mcp` — localhost-only, 421 on a foreign `Host` header. Certify section
9 exercises every read tool both in-process **and** over HTTP against the
live mount.

| Tool | Class | Role |
|---|---|---|
| `get_trace_context` | read | incident-history context — span retrieval is deferred (trigger in §15); says so explicitly in its response |
| `get_service_telemetry` | read | the target's live telemetry (source: `PERSON_API_URL`) — the evidence reconcile compares against |
| `query_runbook` | read | FTS5 retrieval over the runbook corpus |
| `list_recent_incidents` | read | recent incident history |
| `build_dry_run` | pure | the frozen dry-run payload builder (no side effects) |
| `execute_remediation` | **mutator** | the only side-effecting tool — whitelist-enforced, approval-re-validated server-side, writes its operation + attempt rows inside one transaction |

Risk classes come from registry metadata (`none` / `low` / `high`), and the
policy gate reads them (D8). Adding an action is a Sentinel code change —
correct for a whitelist philosophy.

### 6.2 The target-service contract — what replacing person-api would take

> **Derived framing, not a spec claim.** No text in `openspec/specs/` or the
> archives proposes replacing person-api (the only "swap" language in the
> repo is the omlx **model** swap, D1). What follows is derived from the
> verified contracts above — it is what a second target app would have to
> speak to ride the same loop, nothing more.

The loop is target-agnostic at every seam that matters:

1. **Inbound (target → Sentinel):** the frozen analyze payload (§12.1) —
   `service, method, path, status_code, timestamp, request_id, trace_id,
   span_id, error_detail`. person-api's reporter is one implementation;
   any emitter posting this shape (with a real trace identity) is ingested
   identically. `service` defaults to `"person-api"` when absent, and is
   carried through correlation, citations, and ROI as a real dimension.
2. **Outbound telemetry (Sentinel → target):** `GET /api/v1/telemetry/*` —
   read-only, unauthenticated on loopback, and **counter-bearing**: the
   remediation counters (`flush_count`, `reset_count`) exist precisely so
   reconcile can prove a mutation happened when idle telemetry looks
   identical pre/post.
3. **Outbound remediation (Sentinel → target):** `POST
   /api/v1/remediation/{action}` — Bearer control token, fail-closed when
   the server-side token is unconfigured, gate-before-whitelist, and the
   never-5xx posture that lets Sentinel distinguish SUCCEEDED / UNKNOWN /
   FAILED from status codes alone.
4. **The whitelisted action set** lives on the Sentinel side (registry
   metadata + `execute_remediation`), not on the target's: a replacement
   app declares its remediation endpoints, and Sentinel's registry decides
   which are callable, at what risk, and whether each action can prove its
   outcome (the D14 reconcile contract).

So the swap unit is: an app that emits (1), serves (2), and honors (3),
plus a Sentinel registry entry for its actions. The dashboard, approval
flow, operation records, ROI, and certification ladder are all
target-independent — they key off incidents and operations, not off
person-api's internals. What is **not** target-independent today: the RAG
corpus (runbooks + chaos signatures are person-api-shaped) and certify's
live scenarios (they inject person-api's `/test/*` faults).

---

## 7. Configuration and runtime invariants

### 7.1 Sentinel — `aiops_sentinel/config.py` (`SENTINEL_*` env, `.env` at the service root)

`Settings(BaseSettings)`, `env_prefix="SENTINEL_"`, cached factory shared by
the lifespan and the CLI. **This module is the only place the model-id
string may appear in the repo** (D1); the launch script exports nothing —
defaults win, operators override per knob.

| Knob | Default | Notes |
|---|---|---|
| `QWEN_MODEL` | `Qwen4-35B-A3B-oQ4e-mtp` | the single source (D1); swap via env + restart, never code |
| `QWEN_BASE_URL` / `QWEN_API_KEY` | `http://127.0.0.1:8000/v1` / `1234` | omlx dummy key — never a real credential |
| `HOST` / `PORT` | `127.0.0.1` / `8001` | explicit loopback bind (D11) |
| `LLM_TIMEOUT_SECONDS` / `LLM_REPAIR_RETRIES` | `30.0` / `1` | D7 wrapper budget: one repair retry, then fallback |
| `CONFIDENCE_AUTO_THRESHOLD` | `0.6` | **boot validator refuses ≤ 0.5** — the halving invariant (v5 M3): failed citations halve confidence, so a ≤ 0.5 threshold could auto-execute a halved RCA. Refuses boot, never clamps |
| `APPROVAL_TTL_MINUTES` | `30` | D4 — an expired approval can never execute; the claim UPDATE enforces it |
| `APPROVAL_SWEEP_INTERVAL_SECONDS` | `60` | the approval sweep's period — settles expired PENDING approvals + resumes parked threads (`≤ 0` disables the periodic task only; the boot pass always runs). One writer per transition holds: the sweep resumes via the gate's defensive path, never decides |
| `TOOL_TIMEOUT_SECONDS` | `10.0` | D14 per-attempt side-effect budget; timeout → UNKNOWN, never a blind retry |
| `HTTP_CLIENT_TIMEOUT_SECONDS` | `15.0` | v11 M-1 — the shared httpx client's explicit timeout (httpx's implicit 5s default was invisible and fired **before** the D14 budget). **Model validator refuses boot unless strictly > `TOOL_TIMEOUT_SECONDS`** — equality is a race (two timers, one deadline); misattribution would name the wrong knob in reconcile wording. Never clamps — same posture as the halving floor |
| `EXECUTION_RETENTION_DAYS` / `THREAD_RETENTION_DAYS` | `30` / `7` | D9 startup retention sweeps |
| `RAG_TOP_K` | `5` | D5 retrieval width |
| `CORRELATION_WINDOW_SECONDS` | `10` | the v1 correlator concept, now real: the dedupe window on ingest |
| `STATE_DB_PATH` | `<service root>/state/sentinel.sqlite` | v9 m15 anchoring — see below |
| `OPENWINDOW_URL` / `PERSON_API_URL` | `http://127.0.0.1:8003` / `:8002` | the two service seams |
| `CONTROL_TOKEN` | `None` | v4 D1 — `SENTINEL_CONTROL_TOKEN`; unconfigured → mutators fail closed with 503 **naming the env var** (a misconfiguration must be visible, never a silent 401). Read GETs never consult it |

### 7.2 person-api — `app/config.py` (plain env + `.env`)

| Knob | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://localhost:5432/person_api` | `postgresql` prefix gates the PG-only `statement_timeout` server setting |
| `MAX_CONCURRENT` | `10` | one knob, three consumers: semaphore size, engine `pool_size`, telemetry `concurrency_max` |
| `SEMAPHORE_TIMEOUT` | `3.0` | limiter acquire wait → 503 |
| `DB_QUERY_TIMEOUT` | `1.0` | seconds → **milliseconds** via `int(x*1000)` into PG `statement_timeout`; the `/test/db-delay` guard |
| `SENTINEL_URL` | `None` | reporter target; unset = zero outbound connections |
| `SENTINEL_CONTROL_TOKEN` | `None` | same env name Sentinel reads — the shared v4 secret; remediation gate + reporter Bearer |
| `CACHE_TTL` | `600` | active-worker GET cache |
| `DEFAULT_PAGE_SIZE` / `MAX_PAGE_SIZE` | `20` / `100` | pagination (manual validation → 400s, not 422s) |
| `OTEL_TEST_MODE` / `TESTING` | unset | the single test-mode gate (`/test/*` mount + in-memory exporter) |

### 7.3 openwindow — `config/django_settings.py`

`DJANGO_DB_URL` (Postgres) or SQLite default; `DJANGO_DEBUG`,
`DJANGO_ALLOWED_HOSTS`; `SENTINEL_URL` (default `http://127.0.0.1:8001`),
`SENTINEL_CONTROL_TOKEN` (unset → proxies ride no header and Sentinel
fail-closes the mutators), `SENTINEL_TIMEOUT` (5.0; malformed fails loudly),
`OPENWINDOW_RAW_LOG_RETENTION_DAYS` → `RAW_LOG_RETENTION_DAYS` (None unless
set — retention is opt-in), `SENTINEL_HTTP_TRANSPORT = None` (test seam
only). `SECRET_KEY` is a hardcoded dev key — deferred finding (§15).

### 7.4 Runtime invariants (the ones that bite if violated)

- **Path anchoring (v9 m15).** CWD-relative state paths were a
  silent-DB-relocation bug: the CLI and the uvicorn service could open
  *different* SQLite files depending on where the process started. Every
  Sentinel path default anchors to the service root; a **relative**
  `SENTINEL_STATE_DB_PATH` override resolves against the service root too;
  absolute values pass through. The knob must never depend on CWD.
  (person-api's CWD-relative `.env` load is the same species — recorded as
  deferred finding m-5, §15.)
- **The timeout budget fires first (v11 M-1).** With
  `HTTP_CLIENT_TIMEOUT_SECONDS > TOOL_TIMEOUT_SECONDS` boot-enforced, the
  D14 `wait_for` always fires before the client timer, and the exception
  chain classifies honestly:

  | Outcome from `execute_remediation`'s POST | Operation verdict | Reconcile wording |
  |---|---|---|
  | 2xx | `SUCCEEDED` | — |
  | 5xx | `UNKNOWN` ("may have landed") | reconcile against live telemetry |
  | connect error | `FAILED` | retry is safe |
  | `httpx.TimeoutException` | `UNKNOWN` | names the **budget** knob (`TOOL_TIMEOUT_SECONDS`), never the client timeout |

  The injected-client guard means no test or operator path can construct a
  client whose timeout contradicts the budget.
- **`concurrency_in_use()` owns the private reach (v11 m-2).** The
  `_semaphore._value` computation lives in exactly one accessor in
  `middleware.py`; telemetry delegates to it. No cross-module private
  reaches anywhere (D12).
- **Single-process assumption.** `_INGEST_LOCK` / `_STATUS_LOCK` are
  process locks; every server runs `--noreload`. Multi-worker deployment is
  a documented non-goal with its trigger in §15.
- **Boot validators refuse, never clamp.** Two of them exist
  (`CONFIDENCE_AUTO_THRESHOLD`, `HTTP_CLIENT_TIMEOUT_SECONDS`) and both
  name the invariant in the error. A silently clamped knob hides
  misconfiguration; a boot failure names it.
- **`DURABILITY = "sync"` is a module constant** used at every invocation
  site, never retyped (§10) — LangGraph accepts any string silently, and a
  typo would evaporate the crash-resume guarantee.

---

## 8. Data flow — one incident, end to end

The canonical path (certify's LIVE LOOP runs exactly this, twice — once via
a real 504, once via a saturation burst):

```mermaid
sequenceDiagram
  participant PA as person-api :8002
  participant S as aiops-sentinel :8001
  participant LLM as LLM :8000
  participant OW as openwindow :8003
  participant OP as Operator (browser)

  PA->>PA: real fault — limiter 503 or statement_timeout 504
  PA-->>S: POST /api/v1/analyze (frozen payload, real trace_id, fire-and-forget, Bearer if configured)
  S->>S: correlate_and_retrieve — fingerprint · dedupe window · FTS5 retrieval
  S->>LLM: complete_structured(LLMRCAOutput) — unconstrained completion, in-band schema, 1 repair retry
  LLM-->>S: RCA + citations (failed citations dropped, confidence halved)
  S->>S: policy_gate (pure) — AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW
  S-->>OW: POST /api/v1/incidents (best-effort, once per thread; duplicate → ledger row + 201 duplicate:true)
  alt APPROVAL_REQUIRED
    S->>S: interrupt() + checkpoint · approval row PENDING+TTL · operation row
    OP->>OW: decide in the approval queue (CSRF-protected, same-origin)
    OW->>S: POST /api/v1/execute — claims the decision BEFORE resuming the graph
    S->>S: resume — the gate re-executes but only READS the claimed row (§14)
  else nobody decides — the approval sweep settles it
    S->>S: sweep — expired PENDING row → EXPIRED · parked graph resumed via the defensive path (never a decision by the sweep)
    S->>OW: finalize — ROI write-back with outcome "expired" (card: no time-saved headline)
  end
  S->>PA: POST /api/v1/remediation/{action} + Bearer (inside MCP execute_remediation)
  PA-->>S: 2xx → SUCCEEDED · 5xx → UNKNOWN · connect error → FAILED · timeout → UNKNOWN + reconcile (§7.4)
  S->>OW: guarded status → EXECUTED (the execute node is the sole writer)
  S->>OW: finalize — ROI compute + status-checked write-back (one retry, then honest "failed")
  Note over S,OP: UNKNOWN branch — operator reconcile reads the target's LIVE telemetry counters → applied/not_applied verdict; retry only when not applied
```

Three properties make the flow trustworthy, and every contract above serves
one of them:

- **One writer per transition.** Decisions: the `/api/v1/execute` claim
  UPDATE. Status: Sentinel's execute node. ROI: finalize's status-checked
  write-back. Attempts: inside the execution tool's operation transaction.
  No transition has two writers (D9, §14).
- **Honest failure everywhere.** Ingest never-500s on any engine; poll
  feeds answer 502-unavailable rather than faking empty; the decision proxy
  synthesizes UNREACHABLE/REFUSED/MALFORMED instead of lying 200s; the LLM
  wrapper's only exception is `LLMUnavailable`; remediation errors leave
  counters unbumped so UNKNOWN is provable; ROI write-back failure is a
  label, never a crash and never a 5xx.
- **Evidence over assertion.** Citations are validated against the real
  index and halved when wrong; reconcile compares against live telemetry;
  chaos `expected_signals` are validated against a real span exporter;
  certify's every proof section reads live state. Nothing claims what it
  did not observe (v7's whole thesis).

---

## 9. Testing and certification

### 9.1 Suite inventory (current counts)

| Suite | Location | Scale | Flavor |
|---|---|---|---|
| person-api unit | `services/person-api/tests/` | 113 functions / 128 collected | zero-mock; real receiver app, real PG subprocess class |
| aiops-sentinel unit | `services/aiops-sentinel/tests/` | 291 passing | zero-mock; protocol/settings injection seams |
| openwindow unit | `apps/openwindow/tests/` | 158 functions / 168 collected | pytest-django; `SENTINEL_HTTP_TRANSPORT` MockTransport seam |
| chaos | `chaos/` | 17 | declaration-contract span validation against real exporter |
| integration (live E2E) | `integration/` | 23 | mock-free by construction — real subprocesses ×3 + PG + LLM |
| master run | `scripts/run_all_tests.py` | **618 passed, 2 skipped** (5 suites) | the gate; enforceable deadlines (§4.6) |

### 9.2 The zero-mock rule (D12) and its sanctioned seams

`integration/` and `certify.py` are mock-free **by construction**. Unit
tests may inject deterministic doubles, but only through public seams —
never `unittest.mock.patch` of internals:

| Seam | Where | What it doubles |
|---|---|---|
| `StructuredLLM` protocol (constructor arg) | sentinel graph nodes | the LLM |
| `cache_ops=` (constructor arg) | person-api worker routers | cache ops (recording double) |
| `SENTINEL_HTTP_TRANSPORT` (setting) | openwindow proxies | Sentinel's HTTP |
| `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` (env) | certify / integration | forces the approval path — a config knob, never a mock |
| real subprocess servers + real PG | person-api/integration tests | the whole stack |

One sanctioned exception: conftest's `mock_semaphore` fixture patches
`app.middleware._semaphore` as test infrastructure (disables limiting for
CRUD tests) — recorded, not generalized.

The rule's cost is honest: stub-LLM unit tests mean RCA *quality* is
verified only live — certify's live proof sections exist precisely for that.

### 9.3 `certify.py` — the 12-section end-gate

Writes `reports/certification-<UTC stamp>.md`; exit 0/1 is the verdict.
Flags: `--model` (exports `SENTINEL_QWEN_MODEL` before Settings resolve —
D1 single source), `--lookup-p99-ms` (25), `--list-p99-ms` (150); env
overrides for failure-path proofs: `CERTIFY_PG_ADDR`, `CERTIFY_LLM_URL`.
Sections 1–4 **abort the chain** on failure; 5–11 share ONE live harness
session (reusing `integration/conftest.py`) and never abort each other:

1. **PREFLIGHT** — PG reachable, configured model served (stale-model
   warning vs the previous report is non-fatal), langgraph-trio lockstep
   echo, MCP mount health, corpus coverage lint (every runbook recallable
   by signature tokens or ≥3 symptom_keywords). Hard deps missing → FAIL.
2. **TEST SUITES** — all five via `run_all_tests.py`, per-suite counts.
3. **DATASET LOAD** — `load_workers.py` (200K workers).
4. **SLO** — live person-api over the dataset + `bench_latency.py` gate
   (warm p99: lookup < 25ms, list < 150ms).
5. **LIVE LOOP** — two real injections: A, `GET /test/db-delay?delay=5` →
   real 504 → incident → terminal via whitelisted approval; B, saturation
   burst in three phases — harvest (10 holders occupy MAX_CONCURRENT, 12
   staggered floods → real 503s → real LLM analyses → ≥2 PENDING approvals),
   RECONCILE (approve under fresh saturation → remediation POST refused 503 →
   UNKNOWN → reconcile against live telemetry), HITL (drain, approve → clean
   EXECUTED).
6. **EVIDENCE VS RCA** — observed fault evidence side-by-side with the
   generated RCA (root cause, confidence, trace link, action, whitelist
   check, v2 ROI).
7. **HITL PROOF** — `CONFIDENCE_AUTO_THRESHOLD=1.1` forces
   APPROVAL_REQUIRED on a real incident; approval through openwindow's
   decision proxy reaches EXECUTED with final ROI.
8. **CITATION PROOF** — every cited chunk id exists in the real index;
   quotes match chunk bodies.
9. **MCP CONTRACT** — each read tool exercised in-process AND over HTTP
   against the live mount.
10. **RECONCILE PROOF** — reconcile on the UNKNOWN operation reads LIVE
    person-api telemetry; verdict derived from the real snapshot.
11. **TIME SAVED** — per-incident v2 ROI table; `writeback_status` labels,
    never null/fabricated, never a crash.
12. **OVERALL VERDICT** — PASS only if all green; records model id +
    confidence threshold. Signal handlers tear down children and drop the
    temp DB on any kill.

The Run 7 baseline (`reports/baseline.md`, latest run
`certification-20261220T231209Z.md`) is OVERALL PASS with all 12 sections
identical — the regression bar for any future change. (The root README's
"eight sections" claim is stale — §17.)

---

## 10. Dependencies and pins

### 10.1 The langgraph trio moves together or not at all

Root `pyproject.toml` (group `sentinel-v2`):

```toml
"langgraph==1.2.25",
"langgraph-checkpoint-sqlite==3.1.3",
"mcp==2.3.0",
```

- **Lockstep rule:** change langgraph first, then re-lock the whole trio
  (`langgraph-prebuilt`, `langgraph-checkpoint`, `langgraph-sdk`,
  `langchain-core` resolve via `uv.lock`), then run the graph test suite.
  Never bump one alone — proven breakage otherwise (`langgraph-prebuilt`
  1.0.9 broke against older langgraph with `Cannot import name
  'ServerInfo'`). Certify's PREFLIGHT echoes the trio's versions on every
  run.
- **Checkpoint-sqlite floor ≥3.1.2** for one advisory: GHSA-6hmw-9432-67qq
  / CVE-2026-115883 (namespace labels containing `.` could cross namespaces
  in store backends). The design uses a checkpointer, not stores, so the
  advisory's path is not exercised — but the pin clears every known
  advisory, not just reachable ones, so nobody "simplifies" down to 3.1.1.
  Related: `adelete_thread` does not self-`setup()` on a fresh database
  (langgraph#8549, fix PR closed unmerged) — the retention prune runs
  strictly after the startup `saver.setup()`.
- **`mcp==2.3.0` exact** — the SDK moves fast (2.0 → 2.3 in nine weeks);
  re-check before any bump. Its hard deps (`mcp-types`, `httpx2`,
  `sse-starlette`, `python-multipart`, `pyjwt[crypto]`,
  `opentelemetry-api`) ride along locked by `uv.lock`.

### 10.2 Runtime posture pins

- **Model id nowhere but `config.py`** (D1): the Settings default, surfaced
  as `SENTINEL_QWEN_MODEL`. Startup preflight turns a wrong pin into a loud
  boot failure instead of silent fallback. Nothing to drift — there is no
  second copy.
- **`DURABILITY = "sync"` is a module constant** in `workflow.py` (D4),
  used at **every** `ainvoke`/`aupdate_state` call site, never retyped.
  LangGraph does not validate the value (a bogus string is accepted
  silently), and a typo would quietly degrade writes to async and evaporate
  the crash-resume guarantee. One graph test asserts the compiled invocation
  carries it.
- **Checkpoint deserialization is strict-mode, injected at the saver
  constructor** (D4 rule 5):
  `AsyncSqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None))`
  — a SAFE_MSGPACK_TYPES-only allowlist. The vendor env var
  `LANGGRAPH_STRICT_MSGPACK=true` is **not** the control: langgraph 1.2.25
  reads it into a module constant at import time (langgraph#7847, still
  open), and the app imports the saver chain long before the lifespan runs,
  so a lifespan-time set is inert. One behavioral test asserts the
  strictness (a checkpoint blob carrying a disallowed type is refused on
  load).
- **The tax is bounded and re-evaluated:** ~55 transitive packages (58
  measured with exactly the three pins), including langsmith (hard dep,
  stays **off** — no `LANGSMITH_API_KEY` anywhere) pulling a second HTTP
  stack (`httpx2`) alongside the repo's pinned `httpx` — separate
  distributions, confirmed co-resident, no conflict; outbound service calls
  stay on `httpx`. The design avoids `Send` entirely (no fan-out — `Send`
  to an unknown node is silently dropped upstream).

### 10.3 Key locks (`uv.lock`, exact)

| Package | Locked | Declared floor |
|---|---|---|
| fastapi | 0.141.1 | ≥0.136.1 |
| uvicorn[standard] | 0.52.1 | ≥0.47.0 |
| sqlalchemy / asyncpg / aiosqlite | 2.0.51 / 0.31.0 / 0.22.1 | ≥2.0.0 / ≥0.30.0 / ≥0.20.0 |
| pydantic / pydantic-settings | 2.13.4 / 2.15.0 | ≥2.0.0 |
| httpx | 0.28.1 | ≥0.27,<1.0 |
| aiocache | 0.12.3 | ≥0.12.0 |
| opentelemetry-* / instrumentation-fastapi | 1.44.0 / 0.65b0 | ≥1.27.0 / ≥0.48b0 |
| django | ≥5,<6 (lock per `uv.lock`) | — |
| pytest / pytest-asyncio / pytest-django | 8.4.2 / 0.26.0 / locked | ≥8,<9 / pinned |

One workspace, one lock, one `.venv` — the "one-env contract": every suite
runs from the same environment (`uv sync --all-packages` before anything
else, which `run_all_tests.py` does as pre-flight).

---

## 11. Build and ops

### 11.1 Localhost reference mode (what the repo actually ships)

Everything runs on one machine, loopback-only, started by one script:

```bash
uv sync --all-packages          # one env for all suites
./scripts/launch_sentinel_ops.sh   # migrate openwindow → person-api :8002 → sentinel :8001 → openwindow :8003
./scripts/kill_sentinel_ops.sh     # TERM → KILL → verify 8001–8003 free
```

The launcher is opinionated on purpose: migrations **first** (a fresh
checkout that 500s was v3's origin story), a fresh
`SENTINEL_CONTROL_TOKEN` generated per launch if unset (exported, never
printed, never on a command line), health-wait with bounded budgets, port
claims verified by health-endpoint identity (v9 m30), and rollback of
exactly this run's services on INT/TERM mid-launch (v10 M5). Sentinel needs
**no env at all** — Settings defaults win; operators override per knob
(`SENTINEL_QWEN_MODEL`, `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` to force
the approval path, etc.).

Daily commands:

| Task | Command |
|---|---|
| Full test gate | `uv run python scripts/run_all_tests.py` |
| Certification end-gate | `uv run python scripts/certify.py [--model ID]` → `reports/certification-<ts>.md` |
| Load the 200K dataset | `uv run python scripts/load_workers.py` |
| Latency SLO probe | `uv run python scripts/bench_latency.py` |
| Talk to Sentinel directly | `curl :8001/api/v1/...` or `uv run python -m aiops_sentinel <cmd>` |
| Dashboard | `http://127.0.0.1:8003/dashboard/` |
| Raw-log retention | `uv run python apps/openwindow/manage.py prune_raw_logs --days N` |
| Reset Sentinel state | delete `services/aiops-sentinel/state/sentinel.sqlite`, restart |

### 11.2 The gap to production hardening (documented, not built)

This is a **localhost reference system** and says so. The distance to a
production deployment is a list of recorded decisions and deferred findings
— each with its trigger in §15 — not an accident:

- **No CI of any kind** — no `.github/`, no workflows, no lint/type gates;
  all gating is local (`run_all_tests.py` + `certify.py`). Recorded as
  deferred finding M-4 (v10 triage postscript).
- **Auth is one shared secret + loopback binds** — `SENTINEL_CONTROL_TOKEN`
  fronts every mutator; there is no per-caller identity, no TLS, no authN
  layer beyond that by design (scope statement, §15).
- **openwindow's `SECRET_KEY` is a hardcoded dev key** — deferred finding
  M-2; must be sourced from env before any non-loopback deploy.
- **person-api's schema is manual DDL** — no Alembic anywhere in the repo;
  schema evolution is a human procedure (§5.1).
- **Single-process assumption** — ingest/status locks are process locks;
  multi-worker deployment is a documented non-goal with a trigger (§15).
- **Stores are SQLite-by-default** — Sentinel's single file and
  openwindow's default DB; moving off is config-shaped but trigger-gated
  (§15).
- **No span backend** — person-api traces to an in-memory exporter (test)
  or a bounded OTLP fallback; Sentinel is internally untraced (D13);
  cross-service correlation is by key (`trace_id`/`request_id`), not by
  waterfall.
- **person-api's `.env` load is CWD-relative** — the same species as the
  v9 m15 bug Sentinel fixed; recorded as deferred finding m-5.
- **`/test/delay` has no upper cap** — test-mode-only, but recorded as
  deferred finding m-4 (v11 archive) for whoever deploys test mode
  anywhere reachable.

---

## 12. Contract-frozen list

Two wire contracts are frozen and asserted by `test_api_contract`. Frozen
means: the **field set** is stable; values may evolve. Additive fields are
allowed; removals or renames are not. (Neither field set changed in v3–v11 —
v3's ROI fix stamps `received_at` **server-side** at ingest; it never
touched the wire.)

### 12.1 `POST /api/v1/analyze` request payload

Exactly the field set person-api's `SentinelErrorReporterMiddleware` posts
(`services/person-api/app/error_reporter.py`, `_build_event`, verified
against source):

```text
service, method, path, status_code, timestamp,
request_id, trace_id, span_id, error_detail
```

All fields optional — the normalizer tolerates missing keys (defaults,
synthetic trace ids, `service` defaulting to `"person-api"`; a
`{"detail": ...}` JSON body is unwrapped before the RAG signature is
derived). `correlate` derives `endpoint` / `error_signature` /
`error_type` from these fields; the state model's richer shape (including
`received_at`, stamped server-side) is derived, never posted. The response
**envelope** is replaced, not preserved (v1's
`{incident_id, ingested, duplicate, rca, roi}` is gone — the only consumer
is the fire-and-forget reporter, which reads the status code and never
parses the body); v2 returns `analysis_id`, `root_cause`, `confidence`,
`citations`, `recommended_action`, `policy_mode`, … with `incident_id` kept
as an additive correlation handle. Raw-log-text bodies are not accepted —
analyze is JSON-only.

### 12.2 `GET /api/v1/executions` row

v1's field set **frozen**:

```text
incident_id, status, timestamp, dry_run
```

Additive v2 fields (D14): `execution_id`, `thread_id`, `mode`, `model`,
`trace_id`, `operation_id`, `attempt_no`, `request_id`, `action`, `target`,
`duration_ms`. The response envelope is the named-key
`{"executions": [...]}` — v1's frozen shape; the two newer list endpoints
follow the same posture so a future metadata field rides along without
breaking consumers. The contract is the field set, not the values — v1 rows
were `{status: "executed", dry_run: true}` because v1 never really
executed; v2 executes for real (`dry_run: false`, status carries
attempt-level values `STARTED | SUCCEEDED | FAILED | UNKNOWN`). The listing
narrows semantically to *actual handler invocations* (reads
`execution_attempts`); the operations endpoint is the superset.
REJECTED/EXPIRED/MANUAL_REVIEW outcomes live on the operation record,
served by `GET /api/v1/operations`.

---

## 13. Decisions D1–D14 (summary with trade-offs)

Full rationale, probes, and rejected alternatives:
`openspec/changes/archive/2026-12-11-sentinel-ops-v2/design.md`. This table
is the map; v3–v11 amendments are folded in and marked.

| # | Decision | What was decided | Key trade-off |
|---|----------|------------------|---------------|
| D1 | Model single source of truth | No hardcoded model id anywhere; the `Settings` default (`SENTINEL_QWEN_MODEL`) is the single source; startup preflight fails loudly on a mismatch; `certify.py --model` exports the knob before Settings resolve | One-model-at-a-time: swapping models is a config change + restart, and certifying a different model evicts the current one from the shared omlx server (run certify from a dedicated session) |
| D2 | LangGraph adoption | `StateGraph` + Pydantic state + durable checkpointing; lockstep pins; `response_schema` on the interrupt is load-bearing (an invalid resume would otherwise be persisted and re-delivered, poisoning the thread) | ~55 transitive packages, dual HTTP stacks, the lockstep ritual; `Send` avoided entirely |
| D3 | Graph topology | Five nodes, conditional edges off the gate (§3.4); two entry modes (analyze from start, execute resumes) | The gate is the only branch point — every policy outcome is one table row away |
| D4 | HITL: `interrupt()` + `AsyncSqliteSaver` | Pending approvals live in the checkpointer, mirrored into a queryable table (D9); same SQLite file; `DURABILITY="sync"` module constant; gate purity (§14); TTL enforced by the claim UPDATE; server-side authorization on execute; strict-msgpack serde at the saver constructor | Approval state exists in two places — checkpointer = execution truth, table = query truth; insert-if-absent + the EXPIRED check keep them consistent, tests assert it |
| D5 | Runbook RAG | Lexical FTS5 (`bm25()`) over markdown-section chunks; verified citation contract (`doc_id`, `section`, chunk id, score); corpus = runbooks + chaos signatures + resolved incidents; failed citations are dropped and confidence **halved** — and the auto-approve threshold must be > 0.5 or a halved RCA could auto-execute (v5 M3: boot validator refuses, never clamps) | BM25 misses paraphrases — `symptom_keywords` frontmatter widens the lexical surface; the embedder upgrade path is protocol-shaped but unbuilt, behind a trigger (§15) |
| D6 | Tools: one typed registry | Every capability defined once (Pydantic in/out + handler + `risk_class`/`requires_approval`/`side_effects` metadata); two consumers, one definition: the graph via the SDK's in-process client, external hosts via the streamable-HTTP mount at `/mcp` | MCP inside a trusted boundary is overhead *if* it forces a second code path — here it forces none; there is no separate audit-write tool (attempts are written inside the execution tool's operation transaction — a second writer to the same records is rejected by design) |
| D7 | `complete_structured` — the only path to the LLM | Unconstrained completion with the `LLMRCAOutput` schema delivered in band (server-owned fields like `verified`/`fallback` are absent from the schema the model fills); first-complete-object JSON extraction + Pydantic validation as the sole structural guarantee; placeholder `root_cause`/`reasoning` rejected; exactly one repair retry; `LLMUnavailable` is the wrapper's only exception; never-5xx becomes structural | **Lesson (2026-12-25):** the original strict-mode assumption was verified only at a prompt size that didn't trigger the reference server's constrained-decoding degeneracy — live real-size prompts came back as `"..."` placeholders, so `response_format` is withdrawn; the constraint must never be re-added without re-running the variant matrix and `scripts/check_llm.py` |
| D8 | Policy gate | A pure function of the RCA + the action whitelist: first-match-wins table ending in a fail-safe `MANUAL_REVIEW` default; `AUTO` requires ≥1 verified runbook citation; risk classes from registry metadata; the gate synthesizes an `AUTO_APPROVED` row so every execution is authorized by a row; the gate also performs the best-effort openwindow ingest — once per thread ever, guarded because the gate re-executes on resume (v3 replay guard) | Hardcoded risk classes — adding an action is a code change (correct for a whitelist philosophy); the confidence threshold means certify/demo postures diverge by config (1.1 vs 0.6), and the evidence block must record which was used |
| D9 | Durable approval + execution store | `approval_requests` + the D14 pair replace v1's unbounded in-memory list; retention-bounded, restart-durable, dashboard-queryable, attributable; `/api/v1/executions` keeps its v1 shape exactly (§12.2); the execute endpoint is the **sole writer of decisions** (claim-style conditional UPDATE) | Two stores again (checkpoint + tables) — same consistency story as D4's mirror: idempotent transitions + status-checked writes + tests |
| D10 | ROI v2 | Real counters only the durable design can measure: `agent_seconds` — measured from the **server-received** `received_at`, never the event's `timestamp` (v3 D1: a backfilled event used to book hours of "agent time"; the dashboard once summed time saved to −92.8 min), `approval_wait_seconds` (from the approval row — the dominant real-world term), distinct signatures/services computed by correlate from the actual window; write-back checks the response status, one retry, then an honest `failed` label — never a 5xx. `outcome` (approval-expiry-settlement): the lifecycle story derived at compute time — executed / rejected / expired / manual_review / not_executed; additive field, outcome-absent rows read as executed (the legacy rule); the dashboard suppresses the savings headline for non-executed outcomes and the cumulative chip sums executed-only | `approval_wait` is measurable only for APPROVAL_REQUIRED (AUTO executions report 0 — correct, not missing) |
| D11 | Packaging + deletion pass | `aiops_sentinel/` flat package (§3.6); gen-1 code deleted (engine modules, dead correlator classes, sample-data CLI, unmounted openwindow stubs, seven unused root deps); cross-cutting fixes: engine-wide `statement_timeout` (seconds→milliseconds conversion specified), `/test/*` routes gated behind test mode, explicit loopback binds everywhere | The deletion pass is the largest single change; it lands first so feature work starts from a clean baseline |
| D12 | Testing & certification | The zero-mock claim is **scoped in writing**: `integration/` and certify are mock-free by construction (real subprocesses, real HTTP, real PG, real LLM, real checkpointer file, real MCP protocol); unit tests may inject deterministic doubles — but only via protocol/constructor/settings injection (§9.2), never `unittest.mock.patch`, never test access to privates; modules own their internals — cross-module access only through public accessors (v11 m-2: `concurrency_in_use()` owns the semaphore-private reach) | Stub-LLM unit tests mean RCA *quality* is verified only live — certify's live proof sections (HITL, CITATION, MCP CONTRACT, RECONCILE) exist precisely for that |
| D13 | Observability boundary | Sentinel stays internally untraced; `trace_id`/`request_id` propagate through graph state into every structured log line and every store row (cross-service correlation by key, no span backend); tool invocations log `{tool, risk, approval_id, duration_ms, is_error}` | Debugging a bad RCA means reading structured logs + store rows instead of a trace waterfall — acceptable at reference-system incident volumes; OTel deferred with trigger (§15) |
| D14 | Durable Operation Record | `operations` (immutable action definition, authorizing approval ref, evidence, unique `idempotency_key`, lifecycle) + `execution_attempts` (one row per handler invocation). **The operation record wins for business outcome**; the checkpoint is never read to decide "did the action run?". Write-ahead `EXECUTING` before the side effect; timeout/crash → `UNKNOWN` → operator-initiated reconcile (against the target's own telemetry) then retry — never blind-retry, never a timer; startup sweeps `EXECUTING` → `UNKNOWN`. The timeout budget is only real if it fires first: the httpx client's timeout is explicit and boot-enforced strictly above the budget, and `httpx.TimeoutException` is classified as budget-UNKNOWN, never transport-FAILED (v11 M-1, §7.4) | One more table pair + a startup sweep; the reconcile contract pushes complexity into the registry (each mutating tool declares whether it can prove its outcome); `UNKNOWN` operations accumulate visibly on the dashboard when targets can't be queried — which is the point |

---

## 14. Gate purity — code-review checklist

`policy_gate` re-executes from the top on resume (documented LangGraph
behavior — code before `interrupt()` runs twice). Any review of the gate, or
of anything added near it, checks:

- [ ] **Nothing before `interrupt()` but reads and insert-if-absent writes**
      — plus the one guarded external push below. No LLM calls, no
      randomness, no mutating writes. All mutating tool calls live in
      `execute_remediation`, after the interrupt.
- [ ] **The only permitted pre-interrupt effects** are:
      1. the insert-if-absent of the `approval_requests` row
         (`INSERT ... ON CONFLICT(thread_id) DO NOTHING`),
      2. the insert-if-absent of the `operations` row (`ON CONFLICT(thread_id)
         DO NOTHING` — one thread yields at most one operation, D14), and
      3. the best-effort openwindow ingest push (v3 — moved to the gate;
         fire-and-forget, `incident_id` stays null on failure, and guarded
         so it fires **once per thread ever**: on resume it must NOT fire
         again, or an approval landing after the ingest would double-post).
- [ ] **`DO NOTHING`, never `DO UPDATE`.** A `DO UPDATE` variant resets
      `expires_at` to a fresh TTL on every resume (making the EXPIRED path
      dead code) and resurrects rows already marked EXPIRED/REJECTED,
      overwriting the audit trail (`decided_at`, `approved_by`). Rejected by
      probe; stays rejected.
- [ ] **The decision is never written by the gate.** The `/api/v1/execute`
      endpoint claims the decision (`PENDING → APPROVED/REJECTED WHERE
      expires_at > now`); the gate's resume **verifies** the claim instead of
      writing it. No transition has two writers.
- [ ] **Any new side effect added before `interrupt()` is a bug by
      definition** — resume would duplicate it. If an effect genuinely must
      precede the gate, it must be insert-if-absent or keyed idempotent, and
      this checklist updated with the reasoning. (The v3 ingest push entered
      through exactly this path: guarded, best-effort, replay-proof.)
- [ ] **Schema-change rule:** `ApprovalDecision` changes are additive-optional
      within a release line. A breaking change ships with a startup sweep that
      expires PENDING approvals (and their threads) so no old-schema interrupt
      survives a deploy.
- [ ] **Two tests guard this** and must stay green: double-invoke idempotence
      (call the node body twice with the same state; row count unchanged) and
      crash-resume no-duplicates.

---

## 15. Deferred items and triggers

Deliberately not built. Nothing here is "someday maybe" — each item names
the condition that unblocks it, so the deferral is a decision, not drift.

### 15.1 Deferred by design (v2 scope statements, still current)

| Deferred item | Trigger to revisit |
|---------------|--------------------|
| **Embedder / vector search** (D5) | Corpus exceeds **~200 chunks**, or eval-measured recall failure. The `Embedder`/`Retriever` protocols are already in `rag/index.py` — the upgrade path exists without the build. The trigger accounts for the one-model-at-a-time budget (D1): an embedding model would have to share it |
| **OTel spans inside sentinel** (D13) | (a) RCA latency attribution across LLM/retrieval/tools becomes a debugging need, or (b) multi-hop tracing beyond one service is demoed. `mcp` already pulls `opentelemetry-api` — wiring spans later needs no new dependency; the trigger, not the packages, is the gate |
| **Span persistence / trace-context retrieval from person-api** (D13) | When span storage exists to retrieve from. Until then `get_trace_context` returns incident-history context only, and says so explicitly in its response |
| **Automatic reconcile probes / retry timers** (D14) | The **first time an operator has to resolve an `UNKNOWN` operation by hand**. Both steps are operator-initiated by design (`POST /api/v1/operations/{id}/reconcile`, `.../retry`, or the CLI) — there is no timer and no automatic retry, ever; `applied=None` stays `UNKNOWN` and flags MANUAL_REVIEW |
| **Re-evaluating the LangGraph dependency tax** (D2) | langgraph's issue tracker shows **core-execution** bugs (current bug clusters are in stores/checkpointers, not core). Until then the lockstep rule + `uv.lock` bound the tax |
| **Moving stores off SQLite** (D4/D9) | Volume demands it. The stores module is the only file that changes — the saver connection string is config. Not before: localhost incident volume makes write serialization a non-issue, and the single file is the single backup story |

**Scope statements (not deferred items — decisions):** no auth beyond
explicit loopback binds + the shared control token; no multi-model
parallelism or auto-swapping (handled by config + preflight + workflow docs,
not orchestration); no LangSmith/LangGraph Platform/`langgraph-api`/Docker;
no openwindow UI redesign (the approval queue, reconciliation queue,
decision-history and execution-history sections are additive on the same
page); person-api's analyze contract is preserved byte-for-byte (§12.1).

### 15.2 Recorded review findings — deferred with rationale

From the v2+v3 code review (remediated across v4–v9), the v10 review
(v10's `triage.md` postscript), and the v11 review (recorded in the v11
archive). These are **findings-only**: fixing one is a new change, never a
drive-by.

| Finding | Recorded in | Trigger to fix |
|---|---|---|
| **M-2** — openwindow `SECRET_KEY` is a hardcoded dev key | v10 triage → v11 archive | Any deploy beyond loopback; source it from env before then |
| **M-4** — no CI / lint / type gates of any kind | v10 triage → v11 archive | First external contributor or scheduled release; the floor is a CI job running `run_all_tests.py` |
| **m-1** — applied migration `0003` was edited (v9 m25, help_text/comment-only, mirrored in `models.py` so `makemigrations --check` stays clean) | v11 archive | Accepted as-is; revisit only if migration history is ever audited or the DB is rebuilt from a squash |
| **m-4** — `/test/delay` has no upper bound on `delay` | v11 archive | Deploying test mode anywhere reachable; cap the parameter at that point |
| **m-5** — person-api's `.env` load is CWD-relative (the species of the v9 m15 bug Sentinel already fixed) | v11 archive | Running person-api under a service manager or from multiple CWDs; anchor it the way `config.py` anchors `STATE_DB_PATH` |
| **Multi-worker openwindow** — `_INGEST_LOCK`/`_STATUS_LOCK` are process locks; `runserver --noreload` everywhere | v6 design D3 | First multi-worker server deployment (gunicorn/uwsgi); the locks must become DB-level serialization |

---

## 16. Change lineage (v1 → v11)

Every change lives in `openspec/changes/archive/` with its full proposal,
design, tasks, and specs — the authoritative record for anything above.
Version numbers here are **product/release** history: v2 is the release the
architecture describes; v3–v11 are archived change IDs layered on it.

| Archive | Theme | What it changed (one line) |
|---|---|---|
| `2026-09-27-sentinelops-monorepo-build` | gen-1 build | the original monorepo scaffold |
| `2026-09-27-end-to-end-rca-pipeline` | gen-1 pipeline | v1's end-to-end RCA loop — mostly deleted by v2's D11 pass; its two frozen wire contracts survived (§12) |
| `2026-12-11-sentinel-ops-v2` | **the v2 release** | LangGraph pipeline, runbook RAG, MCP tools, durable operations, HITL — produced D1–D14 (§13) and this architecture |
| `2026-12-19-sentinel-ops-v3` | Control Desk truthfulness | ROI `agent_seconds` measured from the server-received `received_at` (the dashboard once summed time-saved to −92.8 min); ingest replay guard on gate resume; `policy_mode`/`policy_reason` passthrough; migration `0004` |
| `2026-12-19-sentinel-ops-v4` | C1 control token | the shared `SENTINEL_CONTROL_TOKEN` seam: gate-before-whitelist on both sides, fail-closed 503 naming the env var, `hmac.compare_digest` |
| `2026-12-19-sentinel-ops-v5` | execution integrity | the halving invariant made boot-enforced: `CONFIDENCE_AUTO_THRESHOLD` validator refuses ≤ 0.5 (M3) |
| `2026-12-19-sentinel-ops-v6` | ingest integrity | the `DuplicateHit` append-only ledger; status vocabulary narrowed to NEW/EXECUTED; the guarded status writer (lock + `select_for_update`); migration `0005` |
| `2026-12-19-sentinel-ops-v7` | verification honesty | fabricated chaos signals killed — `expected_signals` validated against a real span exporter; per-suite deadlines with process-group kills in the runner (M7) |
| `2026-12-19-sentinel-ops-v8` | data hygiene | opt-in `raw_log` retention (`prune_raw_logs`, NULLs never deletes); the dashboard poll never carries raw logs — fetched on demand (D1) |
| `2026-12-19-sentinel-ops-v9` | minor backlog sweep | `STATE_DB_PATH` service-root anchoring (m15); status-writer lock hardening (m21); migration `0003` help_text mirror (m25); launcher port-claim identity check (m30) |
| `2026-12-20-sentinel-ops-v10` | six Majors + cache stats | non-finite JSON guard at ingest (M1); runner signal cascade (M4); launcher mid-launch rollback (M5); cache commit-before-invalidate ordering (D2); tracked cache hit/miss/entries |
| `2026-12-20-sentinel-ops-v11` | timeout budget + hygiene | `HTTP_CLIENT_TIMEOUT_SECONDS` strictly above the D14 budget, boot-enforced, with `TimeoutException` → budget-UNKNOWN classification (M-1); `concurrency_in_use()` owns the semaphore-private reach (m-2); findings m-1/m-4/m-5 recorded (§15.2) |

Reading order for a deep dive: v2's `design.md` (the decisions), then each
later change's `proposal.md` + `tasks.md` — the Majors/minors tables in
v10's `triage.md` and the v11 archive are where the recorded findings live.

---

## 17. Known discrepancies (verified, left as-is)

Found while verifying this document against the working tree. Each is
reported, not fixed — fixing any of them is a change of its own.

| Where | Discrepancy |
|---|---|
| Root `README.md:85` | describes certify output as "all **eight** sections + overall verdict" — `certify.py` emits **12** (§9.3's list). The script is the truth; the README line is stale |
| `services/person-api/README.md:44` | browser hint says `http://localhost:8080` — the launcher runs person-api on **:8002**; :8080 is only the standalone `main.py` default |
| `services/person-api/README.md:91` | "Run all **41** tests" — the suite is 113 test functions / 128 collected (§9.1) |
| `services/person-api/README.md:108` | documents `TEST_DATABASE_URL` as a test knob — **no code reads it**; tests recreate the schema via conftest SQL against `DATABASE_URL` |
| `services/person-api/docs/project_file_reference.md` | describes the deprecated pre-v2 file layout (superseded by §3.6's tree); kept for history |
| `services/person-api/app/main.py:10` | `from app.schemas import ErrorDetail` — dead import, nothing in the module uses it |

None affects runtime behavior; all are documentation/hygiene debt. They are
listed here so the next doc pass can clear them in one commit rather than
rediscovering them.

---

*End of architecture document. Verified against the working tree at
`main` @ `8022fa7` (uncommitted v3–v11 state); every path, route, table,
knob, and test count above was checked against source on the day of writing.*