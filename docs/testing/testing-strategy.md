# Testing Strategy and Quality Gates

This document describes how sentinel-ops is tested: the five gating suites, the
no-mock boundary, per-package unit coverage, the chaos harness contract, the
live integration suite, and the end-gate certification.

Source of truth for the system under test: [Architecture §9](../dev/architecture.md).
See also [Scripts and Operations](../reference/scripts-and-operations.md) and
[Getting Started](../guide/getting-started.md).

## Gating Suites

Local gating is driven by `scripts/run_all_tests.py`, which executes pytest
across all five suites. The suite definitions, verbatim from
`scripts/run_all_tests.py`:

```python
SUITES = [
    {
        "name": "person-api",
        "cwd": "services/person-api",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 120,
        "description": "FastAPI endpoint & telemetry tests",
    },
    {
        "name": "aiops-sentinel",
        "cwd": "services/aiops-sentinel",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "tests_path": "tests",
        "timeout": 120,
        "description": (
            "AI Ops engine — graph, HITL, RAG, policy, operations, "
            "API contract, MCP tools + unit suites"
        ),
    },
    {
        "name": "openwindow",
        "cwd": "apps/openwindow",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 120,
        "description": (
            "Django dashboard (approval queue, reconciliation, history), "
            "ingestion, models"
        ),
    },
    {
        "name": "chaos",
        "cwd": "chaos",
        "args": ["pytest", "test_chaos_harness.py", "-v", "--tb=short"],
        "timeout": 600,
        "description": "Chaos harness — 6 failure scenarios",
    },
    {
        "name": "integration",
        "cwd": "integration",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 900,
        "description": "No-mock live E2E — requires real LLM + Postgres (skips cleanly when absent)",
    },
]
```

| Suite | Working directory | Timeout | What it covers |
| --- | --- | --- | --- |
| person-api | `services/person-api` | 120s | FastAPI endpoint & telemetry tests |
| aiops-sentinel | `services/aiops-sentinel` | 120s | AI Ops engine: graph, HITL, RAG, policy, operations, API contract, MCP tools, plus unit suites (state, store, tools_read, tools_registry, tools_execute, tools_reconcile, tools_prepare) |
| openwindow | `apps/openwindow` | 120s | Django dashboard (approval queue, reconciliation, decision/execution history), ingestion, models |
| chaos | `chaos` | 600s | Chaos harness — 6 failure scenarios |
| integration | `integration` | 900s | No-mock live E2E — requires real LLM + PostgreSQL; skips cleanly when absent |

Gate behavior:

- Pre-flight: the runner automatically runs `uv sync --all-packages` so all
  member dependencies are installed in the shared `.venv`.
- Each suite child runs in its own session (`start_new_session=True`); the
  timeout budget bounds the whole child run. On expiry the runner kills the
  child's entire process group (`os.killpg`) so no orphaned pytest survives
  holding ports 8001-8003.
- INT/TERM to the runner cascades the group kill over the live suite and
  exits non-zero; remaining suites are skipped.
- Statuses per suite: `PASS`, `FAIL`, `TIMEOUT`, `SKIP` (all tests skipped or
  tests directory absent), `ERROR`. Exit code is 1 if any suite failed, else 0.

```mermaid
graph TD
  R[scripts/run_all_tests.py] --> S[uv sync --all-packages]
  S --> A[1. person-api<br/>120s]
  A --> B[2. aiops-sentinel<br/>120s]
  B --> C[3. openwindow<br/>120s]
  C --> D[4. chaos<br/>600s]
  D --> E[5. integration<br/>900s]
  E --> F{All suites PASS/SKIP?}
  F -->|yes| G[exit 0]
  F -->|no| H[exit 1]
```

## The No-Mock Boundary

The no-mock claim is scoped, not absolute:

| Layer | Policy |
| --- | --- |
| Integration suite (`integration/`) | Mock-free by construction: real subprocesses, real HTTP, real PostgreSQL, real LLM, real checkpointer file |
| `scripts/certify.py` | Mock-free by construction (same live-stack discipline as the integration suite) |
| Unit tests (`services/*/tests/`, `apps/*/tests/`) | Deterministic doubles allowed ONLY via protocol/constructor/settings injection — never `unittest.mock.patch` of internals |

Verbatim from `integration/conftest.py` (module docstring):

```python
"""No-mock live E2E harness (D12) — v2.

Spawns real subprocesses — person-api :8002, sentinel :8001, openwindow :8003 —
against real PostgreSQL. openwindow gets a unique temporary database
(openwindow_test_<uuid>) per session, migrated before use and dropped on
teardown. Sentinel gets a real per-session state file (checkpoints, approvals,
operations, attempts — durability is real SQLite, D4/D14). No mocks anywhere:
real HTTP, real DB, real LLM at 127.0.0.1:8000/v1.

Model pinning (D1): the harness never pins a model id. Sentinel's Settings
default is the single source of truth — preflight verifies the LLM endpoint
serves exactly that model, and the skip names it when it does not.

Approval determinism (Task 6.1): SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1 puts
every confidence below the auto band, so whitelisted actions deterministically
land on APPROVAL_REQUIRED — a configuration knob, never a mock.
"""
```

Verbatim from `services/aiops-sentinel/tests/conftest.py` (module docstring):

```python
"""Shared fixtures for the Task 4.1 tools suite.

D12 discipline: every double is a CONSTRUCTOR ARGUMENT (a tmp-file SQLite
store, an ``httpx.MockTransport`` client, a ``Retriever`` stub) — nothing
patches internals, no ``unittest.mock``. The store helpers seed rows through
the SAME store functions the graph paths use (approvals/operations/attempts),
so a test's seeded state is structurally identical to production state.
"""
```

### Injection instead of patching — fixture example

Doubles are wired through constructors and settings, verbatim from
`services/aiops-sentinel/tests/conftest.py`:

```python
@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        STATE_DB_PATH=tmp_path / "state" / "sentinel.sqlite",
        PERSON_API_URL="http://person.test",
        OPENWINDOW_URL="http://openwindow.test",
        # Short budget so the timeout -> UNKNOWN path is testable in ms.
        TOOL_TIMEOUT_SECONDS=0.5,
        # v4 D1 — configured by default (see CONTROL_TOKEN above); the auth
        # matrix tests flip it to None / present explicit credentials.
        CONTROL_TOKEN=CONTROL_TOKEN,
    )
```

Remote services are doubled with a programmable `httpx.MockTransport` passed
into the client constructor — same file:

```python
class FakeRemote:
    """Programmable transport double. Arm routes per test:

        remote.route("GET", "/api/v1/telemetry/cache", httpx.Response(200, json={...}))
        remote.route("POST", "/api/v1/remediation/flush_cache", handler_fn)

    A handler fn receives the httpx.Request and returns an httpx.Response
    (or raises — e.g. ``httpx.ConnectError`` to simulate a dead target).
    Unarmed routes answer 500 with a detail naming the missing route, so an
    unexpected call fails loudly instead of silently passing.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._routes: dict[tuple[str, str], Any] = {}

    def route(self, method: str, path: str, responder: Any) -> None:
        self._routes[(method.upper(), path)] = responder

    def paths_called(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests]

    def transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            responder = self._routes.get((request.method, request.url.path))
            if responder is None:
                return httpx.Response(
                    500,
                    json={
                        "detail": (
                            f"FakeRemote: no route armed for "
                            f"{request.method} {request.url.path}"
                        )
                    },
                )
            if callable(responder):
                result = responder(request)
                # Responders may be sync OR async (the write-ahead probe
                # needs to read the store mid-call — that requires await).
                if inspect.isawaitable(result):
                    result = await result
                return result
            return responder

        return httpx.MockTransport(handler)


@pytest.fixture
def remote() -> FakeRemote:
    return FakeRemote()


@pytest_asyncio.fixture
async def http(remote):
    client = httpx.AsyncClient(transport=remote.transport())
    yield client
```

```mermaid
graph LR
  subgraph Allowed["Allowed: injection"]
    C[Constructor args] --> T[Production code under test]
    S[Settings object] --> T
    P[Protocol stub e.g. Retriever] --> T
  end
  subgraph Forbidden["Forbidden"]
    M[unittest.mock.patch] -.->|never| T2[Internals]
  end
```

## Unit Coverage by Package

Counts are `def test_` functions per file (parametrized cases count once).

### `services/person-api` — FastAPI endpoint & telemetry

| File | Tests | Covers |
| --- | --- | --- |
| `test_active.py` | 17 | Active-worker CRUD, validation, pagination, 404s |
| `test_inactive.py` | 11 | Inactive-worker CRUD, validation, pagination |
| `test_factory.py` | 6 | Active/inactive route isolation (five routes each, no cross-visibility) |
| `test_concurrency.py` | 7 | Concurrency semaphore: cap enforcement, release, no starvation |
| `test_cache_consistency.py` | 4 | M2: cache-invalidation ordering + freshness contract |
| `test_db_timeout.py` | 7 | DB query timeout guard, `/test/db-delay` route, 504 behavior, test-route gating |
| `test_endpoint_telemetry.py` | 15 | OTel span generated for every worker endpoint (incl. error paths) |
| `test_telemetry.py` | 4 | Span generation for 200/404/400 requests |
| `test_telemetry_cache.py` | 5 | Cache telemetry endpoint, hit/miss counters, expiry, invalidation |
| `test_telemetry_pool.py` | 3 | Pool telemetry endpoint, in-use tracking |
| `test_error_reporter.py` | 8 | Fire-and-forget Sentinel error reporter (D3/D4): 5xx reported, 4xx never, timeout swallowed |
| `test_remediation.py` | 6 | Task 4.1 remediation surface (flush_cache, reset_pool counters) |
| `test_remediation_auth.py` | 10 | v4: control-plane token gate on the mutator (503/401 matrix) |
| `test_logging.py` | 4 | Structured 8-field JSON request logging, trace-id parity |
| `test_request_id.py` | 4 | Request-id generation, honoring inbound ids, 503 carries id |
| `test_otel_fallback.py` | 2 | M6: bounded, loud span fallback |

### `services/aiops-sentinel` — AI Ops engine

| File | Tests | Covers |
| --- | --- | --- |
| `test_state.py` | 25 | Task 5.1: graph/state schema pins, vocabularies, strict LLM family |
| `test_store.py` | 22 | Task 5.1: store CRUD pins (D9 writer split, D14 lifecycle, D4 retention) |
| `test_policy.py` | 11 | D8 policy table as pure unit tests (fail-safe routing) |
| `test_rag.py` | 30 | Task 5.2: FTS5 retrieval, stable chunk ids, citation verification, halving |
| `test_graph.py` | 10 | Task 5.3: graph routing + state (auto/manual/approval branches) |
| `test_hitl.py` | 7 | Task 5.3: HITL interrupt, D9 claim protocol, gate purity |
| `test_operations.py` | 18 | Task 5.4a/5.4c: operations surface (D14) — list, detail, reconcile, retry |
| `test_api_contract.py` | 58 | Task 5.4: frozen v1 field set, analyze/execute/acknowledge routes, CLI |
| `test_tools_registry.py` | 7 | Registry contract: six tools, model annotations, ToolError |
| `test_tools_read.py` | 15 | Read-tool handlers: trace context, telemetry, runbook, incidents |
| `test_tools_prepare.py` | 5 | build_dry_run payload construction |
| `test_tools_execute.py` | 26 | execute_remediation operation transaction (D14), outcome mapping |
| `test_tools_reconcile.py` | 9 | Reconcile handlers: verdict derived from evidence (D14/F1) |
| `test_tools_mcp.py` | 17 | Task 4.2: MCP surface (D6) — in-process client + HTTP mount |
| `test_control_token.py` | 16 | v4: control-plane token gate (D1/D2) |
| `test_config.py` | 11 | v5 D4: threshold/timeout validators, path anchoring |
| `test_llm_client.py` | 20 | LLM wrapper boundary: JSON extraction, repair retry, schema delivery |
| `test_roi.py` | 6 | v3 D1/D2: ROI honesty (received_at basis, confidence credit) |
| `test_approval_sweep.py` | 12 | Approval-expiry settlement sweep (startup + loop, idempotent) |
| `test_check_llm_probe.py` | 2 | Shape-parity pin for `scripts/check_llm.py` |

### `apps/openwindow` — Django dashboard

| File | Tests | Covers |
| --- | --- | --- |
| `test_dashboard.py` | 94 | Dashboard render, guarded incident-status route, approval/decision/reconcile feeds, CSRF, ROI edge cases |
| `test_data_endpoint.py` | 10 | Additive `GET /dashboard/data/` endpoint (counts, totals, raw log) |
| `test_ingest.py` | 36 | Ingestion endpoint + 10-minute idempotency guard, policy fields, numeric edge cases |
| `test_ingest_contract.py` | 9 | Extended ingest contract (raw log, ROI persistence, health) |
| `test_models.py` | 13 | Incident Django model: validation, defaults, ordering |
| `test_prune_raw_logs.py` | 7 | `prune_raw_logs` management command (v8, D2) |

## Chaos Harness

`chaos/harness.py` simulates failure scenarios against person-api in-process
(ASGI transport, SQLite, in-memory OTel exporter). The `expected_signals`
declaration contract, verbatim from the module docstring:

```python
"""Chaos harness for simulating failure scenarios against person-api.

Each scenario function returns a dict with:
- scenario: str — the scenario name
- success: bool — whether the scenario executed as expected
- status_codes: list[int] — HTTP status codes observed
- expected_signals: list[str] — DECLARED expected signals keyed to the
  scenario's observable outcome. This is a declaration contract, NOT
  harness-detected telemetry: the harness observes no spans itself, and
  the test suite validates these declarations against the real span
  exporter (InMemorySpanExporter) — see chaos/test_chaos_harness.py.
- message: str — human-readable summary
"""
```

Key property: the harness never asserts on telemetry itself. Tests validate
the declared signals against the real span exporter, so a scenario whose
signals drift from actual behavior fails loudly.

### Scenarios

Six in-process scenarios run by `run_all_scenarios()`; a seventh
(`scenario_db_timeout`) is live-only and deliberately excluded from
`ALL_SCENARIOS`:

```python
# The six in-process scenarios. scenario_db_timeout is deliberately NOT in
# this list: it requires a live person-api backed by PostgreSQL (see above)
# and is exercised by the gated live test, not the in-process suite.
ALL_SCENARIOS = [
    scenario_db_latency,
    scenario_pool_exhaustion,
    scenario_slow_unindexed_search,
    scenario_cache_staleness,
    scenario_retry_storm,
    scenario_dependency_timeout,
]
```

| Scenario | Injected fault | Expected outcome | `expected_signals` |
| --- | --- | --- | --- |
| `db_latency` | `/test/delay?delay=3.0` | Slow response, high span duration | `span.high_duration` |
| `pool_exhaustion` | 15 concurrent delays > semaphore timeout | Some 503s | `span.error_503` |
| `slow_unindexed_search` | 200 seeded workers, list limit=100 | Large scan succeeds | `span.slow_query` |
| `cache_staleness` | Direct DB mutation bypassing API cache | API returns stale cached name | `cache.stale_read` |
| `retry_storm` | 20 simultaneous delay requests | 5xx failures under load | `span.error_503` |
| `dependency_timeout` | 11 blocking requests saturate the semaphore | 503/504 under timeout pressure | `span.timeout` |
| `db_timeout` (live only) | `pg_sleep` beyond `DB_QUERY_TIMEOUT` | Real 504 from the guard | `span.timeout_504` |

### Conftest wiring

`chaos/conftest.py` reuses the person-api test fixture pattern:

- Sets `MAX_CONCURRENT=10` and `OTEL_TEST_MODE=1` before any app imports.
- Builds an async SQLite engine (`test_chaos_db.sqlite`) and overrides the
  app's `get_session` dependency:

```python
app.dependency_overrides[get_session] = _get_test_session
```

- `setup_db` (session-scoped) creates/drops the `workers` table; `clear_db`
  (autouse) clears rows and resets the concurrency semaphore between tests so
  the pool-exhaustion scenario cannot leak 503s into later tests.
- `in_memory_exporter` (autouse) returns the shared `InMemorySpanExporter`,
  cleared before each test — this is the exporter the tests validate
  `expected_signals` against.
- `client` is an `httpx.AsyncClient` over `ASGITransport(app=app)` — no real
  network.

```mermaid
graph LR
  T[test_chaos_harness.py] --> H[harness.py scenarios]
  H -->|ASGITransport| A[person-api app]
  A --> DB[(SQLite test_chaos_db.sqlite)]
  A --> E[InMemorySpanExporter]
  T -->|validates expected_signals against| E
```

## Integration Suite (Live, No-Mock)

The `integration/` suite is the mock-free E2E leg. Spec:
[openspec/specs/live-integration-tests](../../openspec/specs/live-integration-tests/spec.md).
The session-scoped
`live_stack` fixture in `integration/conftest.py` brings up the whole stack
for real. What it starts, verbatim:

```python
@pytest.fixture(scope="session")
async def live_stack() -> AsyncGenerator[dict, None]:
    try:
        await preflight()
    except PreflightMissing as exc:
        pytest.skip(str(exc))
```

and the session setup body, verbatim:

```python
    children: dict[str, subprocess.Popen] = {}
    try:
        db_name = await create_temp_db()
        db_dsn = target_dsn(db_name)
        state_dir = tempfile.mkdtemp(prefix="sentinel-e2e-state-")
        state_db = str(Path(state_dir) / "sentinel.sqlite")

        run_migrations(db_dsn)
        for name, port, _url, cwd, args, extra_env in service_specs(state_db):
            if port_in_use(port):
                raise HarnessError(f"port {port} already in use — cannot start {name}")
            db_dsn_arg = db_dsn if name == "openwindow" else None
            children[name] = start_service(name, port, cwd, args, extra_env, db_dsn_arg)
```

Per session, the harness:

1. **Preflight** — checks PostgreSQL at `localhost:5432` and the LLM at
   `http://127.0.0.1:8000/v1`; missing dependencies `pytest.skip` with the
   address named. Preflight also verifies the LLM serves exactly Sentinel's
   Settings default model (D1: the harness never pins a model id).
2. **Temp database** — creates a unique `openwindow_test_<uuid>` PostgreSQL
   database, runs openwindow migrations against it, drops it on teardown.
3. **Real subprocesses** (from `service_specs`, verbatim commands):
   - person-api `:8002` — `uvicorn app.main:app` against
     `postgresql+asyncpg://localhost:5432/person_api`, `OTEL_TEST_MODE=1`
     (fault-injection `/test/*` routes), `SENTINEL_CONTROL_TOKEN` set.
   - sentinel `:8001` — `uvicorn aiops_sentinel.api:app` with
     `SENTINEL_QWEN_BASE_URL` at the local LLM, `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1`
     (config knob that forces APPROVAL_REQUIRED deterministically — never a
     mock), and `SENTINEL_STATE_DB_PATH` at a real per-session SQLite file
     (checkpoints, approvals, operations, attempts are durable, D4/D14).
   - openwindow `:8003` — `manage.py runserver --noreload` pointed at the
     temp DB, with the control token for its server-side decision proxies.
4. **Readiness** — each service must return health 200 within 30s; a service
   whose process died early is an absent dependency (skip with log tail); a
   live-but-unhealthy service is a hard harness failure.
5. **Teardown** — one `try/finally`: stop children (report, never raise),
   drop-or-report the temp DB, remove the state dir.

### `e2e_helpers.py` capabilities

Shared helpers, verbatim module docstring:

```python
"""Shared helpers for the no-mock live E2E tests (v2).

Everything here is real: real HTTP against the live stack, real log lines from
the person-api structured logger, real PostgreSQL-backed dashboard data, real
LLM output. The v2 contracts these helpers encode:

- analyze responses carry NO ``ingested``/``duplicate`` flags — duplicate
  suppression is asserted out-of-band (openwindow incident counts).
- decisions are thread-keyed (``analysis_id`` = thread_id) and ride openwindow's
  decision proxy (the sole decision surface).
- the harness runs Sentinel at CONFIDENCE_AUTO_THRESHOLD=1.1, so whitelisted
  actions deterministically pause at APPROVAL_REQUIRED; the retry helpers here
  absorb the LLM's freedom to propose manual_review or degrade to fallback.
"""
```

| Helper | Capability |
| --- | --- |
| `traces_for_request_ids` | Pulls trace ids for request ids out of real person-api log lines |
| `raw_trace` / `incident_raw_log` | Extract raw trace from an incident's raw_log / fetch it from openwindow |
| `incidents_matching` | Query openwindow incidents matching criteria |
| `synthetic_event` | Build a reporter-shape event (uuid, timestamps, evidence flavor) |
| `expected_incident_fingerprint` | Compute the fingerprint openwindow should derive |
| `force_approval` | POST fresh events until analyze pauses at APPROVAL_REQUIRED (bounded retry budget absorbs MANUAL_REVIEW/fallback outcomes and transient 5xx) |
| `approve_via_proxy` | Decide through openwindow's decision proxy (the sole decision surface) |
| `control_auth_headers` | Bearer headers for direct gated Sentinel mutator calls |
| `find_approval_for_incident` | Locate the approval row for an incident's root cause |
| `poll_incident_with_roi` | Poll `/dashboard/data/` until the incident row has a roi object (roi is finalize-only) |
| `seed_terminal_incident` | Drive one fresh event to a terminal roi-bearing incident, disjoint from fault tests via SEED_SERVICE |

### What each integration test proves

| File | Tests | Proves |
| --- | --- | --- |
| `test_preflight.py` | 4 | Preflight skips name exact addresses; unhealthy service aborts naming service + port and stops all children |
| `test_live_stack.py` | 4 | All three services healthy on a fresh temp DB; temp DB created and migrated; data endpoint works; untokened mutator refused 401 |
| `test_e2e_approve.py` | 1 | Full governed loop: real fault → analyze → approval visible via API + openwindow queue → approve via decision proxy → execution evidence |
| `test_e2e_db_timeout.py` | 2 | Real `pg_sleep` → real 504 from the guard → reporter → real LLM RCA → incident with roi; under-timeout control yields no incident |
| `test_e2e_pool_exhaustion.py` | 2 | 12 concurrent real requests → real 503s → incident whose evidence carries the real OTel trace id; ≤10 concurrent control yields none |
| `test_e2e_duplicate.py` | 1 | Two identical events → exactly one openwindow incident (out-of-band assertion) |
| `test_e2e_ingest_validation.py` | 5 | Postgres varchar limits enforced by view validation (over-length 400s, non-finite floats, dedupe of long root causes) |
| `test_e2e_backfill_roi.py` | 1 | Backfill event (6h old stamp) gets honest ROI, not stamp-driven negative time-saved |
| `test_e2e_dashboard.py` | 2 | Live dashboard renders a seeded real-LLM incident with root cause and ROI story |
| `test_e2e_raw_log_retention.py` | 1 | Light-poll query shapes + retention command behave identically on PostgreSQL (engine-divergence check) |

```mermaid
graph LR
  subgraph live_stack fixture
    PG[(PostgreSQL localhost:5432)]
    LLM[Real LLM 127.0.0.1:8000/v1]
    PA[person-api :8002<br/>subprocess]
    SEN[sentinel :8001<br/>subprocess + real SQLite state]
    OW[openwindow :8003<br/>subprocess + temp DB]
  end
  PA -->|reporter POST| SEN
  SEN -->|RCA analyze| LLM
  SEN -->|ingest / approvals| OW
  OW -->|decision proxy| SEN
  PA --> PG
  OW -->|openwindow_test_uuid| PG
```

## Certification (`scripts/certify.py`)

The end-gate. Spec:
[openspec/specs/scale-certification](../../openspec/specs/scale-certification/spec.md).
Twelve sections run in order:

| # | Section | What it proves |
| --- | --- | --- |
| 1 | PREFLIGHT | PostgreSQL + LLM reachable; configured model served (D1, listing recorded); langgraph-trio lockstep; MCP mount health; corpus coverage lint. Either hard dependency missing → FAIL + non-zero exit — certification never silently passes |
| 2 | TEST SUITES | All five suites via `scripts/run_all_tests.py`; per-suite collected/passed counts recorded |
| 3 | DATASET LOAD | `scripts/load_workers.py` — 200K workers (50K active / 150K inactive) |
| 4 | SLO | Live person-api on :8002 over the 200K dataset + `scripts/bench_latency.py` gate (lookup warm p99 < 25 ms, indexed list warm p99 < 150 ms) |
| 5 | LIVE LOOP | Runner's own dedicated live harness; injection A (real reporter path: 504 → incident) and injection B (saturation burst: harvest / reconcile / HITL phases) |
| 6 | EVIDENCE VS RCA | Observed fault evidence side-by-side with the generated RCA |
| 7 | HITL PROOF | `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` (config knob, never a mock) forces APPROVAL_REQUIRED; approve → EXECUTED |
| 8 | CITATION PROOF | Every cited chunk id exists in the real index; every quote matches the chunk body |
| 9 | MCP CONTRACT | Each read tool exercised in-process AND over HTTP |
| 10 | RECONCILE PROOF | Reconcile handler reads LIVE person-api telemetry; verdict derived from that real snapshot |
| 11 | TIME SAVED | Per-incident v2 ROI table; writeback_status labels, never null/fabricated |
| 12 | OVERALL VERDICT | PASS only if every gate section is green; records model id + confidence threshold |

PASS/FAIL semantics (verbatim from `scripts/certify.py` docstring):

```text
 12. OVERALL VERDICT — PASS only if every gate section is green; the verdict
                       block records the model id and the confidence
                       threshold used.

Writes reports/certification-<ts>.md; exit code = verdict (0 PASS / 1 FAIL);
teardown stops all child processes.
```

Certification is mock-free by construction like the integration suite.
Contrast with the integration suite's skip behavior: the integration suite
may skip cleanly when a live dependency is absent; certification must FAIL.

### Report evidence

Each run writes `reports/certification-<UTC timestamp>.md` containing the
environment header (host, Python version, preflight targets, model id,
confidence threshold), one `##` section per gate with PASS/FAIL status, and
the overall verdict block with the section table. `reports/baseline.md`
records the pre-implementation baseline suite counts. Full detail on report
format and the certify CLI lives in
[Scripts and Operations](../reference/scripts-and-operations.md).

## How to Run Everything

Prerequisites: PostgreSQL at `localhost:5432` (person-api DSN
`postgresql+asyncpg://localhost:5432/person_api`) and the local LLM at
`http://127.0.0.1:8000/v1` serving Sentinel's Settings default model. The
unit suites (person-api, aiops-sentinel, openwindow, chaos) run with nothing
external. See [Getting Started](../guide/getting-started.md) for setup.

Full gate — all five suites, with a `uv sync --all-packages` pre-flight
(verbatim from `scripts/run_all_tests.py`):

```text
Usage:
    uv run python scripts/run_all_tests.py
```

End-gate certification — 12 sections, writes `reports/certification-<ts>.md`,
exit code = verdict:

```sh
uv run python scripts/certify.py
```

Individual suites (run from the suite's working directory):

```sh
cd services/person-api && uv run pytest tests/ -v
cd services/aiops-sentinel && uv run pytest tests/ -v
cd apps/openwindow && uv run pytest tests/ -v
cd chaos && uv run pytest test_chaos_harness.py -v
cd integration && uv run pytest tests/ -v
```

The integration suite skips cleanly when the LLM or PostgreSQL is absent
(naming the exact address); certification instead fails preflight.
