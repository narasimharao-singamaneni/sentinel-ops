## MODIFIED Requirements

### Requirement: Zero mocks
The integration suite SHALL contain no mocks, stubs, fakes, or monkeypatched service behavior. The following are explicitly forbidden inside this suite: `httpx.MockTransport`, `ASGITransport`, in-process FastAPI/Django test clients for cross-service tests, monkeypatching service internals, fake DB drivers, fake LLM servers, and stubbed subprocesses. All services under test SHALL run as real processes communicating over real localhost HTTP; the database SHALL be real PostgreSQL; the LLM SHALL be the real local endpoint at port 8000; the LangGraph checkpointer SHALL be a real SQLite file; MCP tools SHALL be exercised over the real protocol (the SDK's in-process client, plus one read tool over the HTTP mount). Skipping a missing external dependency is an allowed precondition; fabricating or simulating a dependency is not. The no-mock claim is scoped in writing: `integration/` and certification are mock-free by construction, while unit suites MAY inject deterministic doubles — but only via protocol injection (a constructor-argument stub such as a `StructuredLLM` passed to the graph factory), never `unittest.mock.patch` of internals, and never test access to privates.

#### Scenario: No mock constructs in the suite
- **WHEN** the integration suite source is inspected
- **THEN** it contains none of the forbidden constructs, and any double injected in a unit suite is a constructor argument, not a patch

#### Scenario: Real protocol for tools
- **WHEN** MCP tools are exercised in verification
- **THEN** calls go through the SDK client with real schema validation and real `is_error` semantics, and one read tool also runs over the HTTP mount

### Requirement: Live harness
The suite SHALL start, as a session-scoped fixture, real subprocesses with the full wired environment configuration:
- person-api on :8002 with PostgreSQL DSN `postgresql+asyncpg://localhost:5432/person_api` and `SENTINEL_URL=http://127.0.0.1:8001`
- Sentinel on :8001 with `SENTINEL_QWEN_BASE_URL=http://127.0.0.1:8000/v1`, `SENTINEL_QWEN_API_KEY=1234`, `SENTINEL_OPENWINDOW_URL=http://127.0.0.1:8003`, and a real state file for checkpoints, approvals, operations, and attempts — the model id is NOT pinned by the harness (it imports Sentinel's Settings default, the single source of truth)
- openwindow on :8003 via `manage.py runserver 8003 --noreload` with `SENTINEL_URL=http://127.0.0.1:8001` (the v2 name the decision proxy binds — the retired callback env var is gone), running against a **fresh temporary PostgreSQL database per session** (not SQLite)

The temporary openwindow database SHALL be a unique local PostgreSQL database per session (e.g. `openwindow_test_<uuid>`), migrations SHALL be run against it before use, and it SHALL be dropped during teardown. The harness MUST wait for readiness using: person-api `GET /health`, Sentinel `GET /health`, openwindow `GET /health/` — a bounded 30-second wait per service. If a service fails to become healthy, the session MUST be aborted with a clear message naming the service and port. Teardown MUST stop all child processes.

#### Scenario: Services reach healthy state
- **WHEN** the harness session starts with all dependencies present
- **THEN** all three services report healthy via their respective health endpoints and migrations have run on a freshly created `openwindow_test_<uuid>` PostgreSQL database before any test executes

#### Scenario: Unhealthy service aborts with identification
- **WHEN** one service fails to become healthy within its 30-second wait
- **THEN** the session aborts with a message naming that service and its port, and all started child processes are stopped

#### Scenario: Temporary database lifecycle
- **WHEN** a harness session completes (pass or fail)
- **THEN** its `openwindow_test_<uuid>` database has been dropped from PostgreSQL

### Requirement: Duplicate suppression
The suite SHALL verify that two identical error events reported within the dedupe window result in exactly one tracked incident in openwindow. Suppression is asserted out-of-band: the v2 analyze response carries no `ingested`/`duplicate` flags, so the assertion is the openwindow incident count (and the second response's `incident_id` referencing the existing incident when openwindow reports it).

#### Scenario: Same fault twice yields one incident
- **WHEN** the same error event is pushed through analyze twice within the dedupe window
- **THEN** openwindow contains exactly one incident for that evidence and no duplicate incident is created

### Requirement: Approve-to-execution loop
The suite SHALL drive a live incident through the approval path and SHALL assert Sentinel execution deterministically through `GET /api/v1/executions` (an attempt row for the thread is present, carrying the frozen v1 field set) and/or `GET /api/v1/operations` — not by log parsing only — and SHALL verify the incident transitions to EXECUTED. Re-execution for the same thread SHALL resolve to `ALREADY_DECIDED` (HTTP 200 with the lifecycle status — never a second handler invocation).

#### Scenario: Approval executes end-to-end and is listed
- **WHEN** the suite approves a live pending approval through openwindow's approval queue (the proxy view — the sole decision surface)
- **THEN** the execute response is 200 with `status: "EXECUTED"`, `GET /api/v1/executions` contains an attempt row for that thread, and the incident status is EXECUTED

#### Scenario: Re-approval does not re-execute
- **WHEN** the suite sends execute again for the same thread
- **THEN** the response status is `ALREADY_DECIDED` and the attempt count for that operation is unchanged

### Requirement: Master runner registration
The integration suite SHALL be registered in the master test runner with a long timeout (900 s), SHALL skip cleanly when its external dependencies are absent (keeping CI green), and the runner's suite list SHALL include the v2 unit suites (`test_graph`, `test_hitl`, `test_rag`, `test_policy`, `test_operations`, `test_api_contract`, `test_tools_mcp`) alongside the existing unit suites, all remaining green.

#### Scenario: Runner includes the live suite
- **WHEN** the master runner is executed
- **THEN** it runs all suites including the integration suite (pass-or-skip, never failing from configuration) and the v2 unit suites, with the existing unit suites passing

## ADDED Requirements

### Requirement: Graph-level end-to-end loop
The suite SHALL verify the v2 graph path end-to-end against live services: inject a real fault → analyze → the approval becomes visible via `GET /api/v1/approvals` → approve via openwindow's approval queue (proxy view) → execution evidence from `GET /api/v1/executions` → the incident shows EXECUTED (written by the graph through the guarded status route). The harness SHALL configure `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` so the approval path is exercised deterministically — a configuration knob, not a mock. Citation validation SHALL be asserted against live RCA output: every cited chunk id exists in the index and every quote matches the chunk body.

#### Scenario: Fault becomes a governed execution
- **WHEN** a real injected fault is analyzed, the resulting approval is granted through the dashboard path, and execution completes
- **THEN** the approval was visible in `/api/v1/approvals` before the decision, execution evidence exists afterward, the incident is EXECUTED, and the live RCA's citations all validate against the index