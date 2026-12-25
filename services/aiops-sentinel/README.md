# AI Ops Sentinel (v2)

Autonomous incident analysis service. A structured error event (posted by
person-api's 5xx-only error reporter) flows through a **LangGraph RCA state
machine** against a local Qwen LLM and an **FTS5 runbook knowledge base**,
produces a strictly-validated `RCAResponse` with **verified citations**, and
lands on one of three policy outcomes: inline **AUTO** execution, a durable
**APPROVAL_REQUIRED** human decision, or **MANUAL_REVIEW**. Every decided
remediation is a durable **Operation Record** (stable identity across
retries and restarts), and every incident carries an auditable **ROI v2**
report.

No external LLM API is used. The only LLM dependency is a local
OpenAI-compatible endpoint (default `http://127.0.0.1:8000/v1`). Sentinel
binds loopback (`127.0.0.1:8001`) and is reached only by same-machine
services.

---

## Architecture

The pipeline is a five-node LangGraph `StateGraph` (wired in
`graph/workflow.py`, node bodies in `graph/nodes.py`, typed state in
`graph/state.py`):

```mermaid
graph TD
    START([START]) --> N1[correlate_and_retrieve]
    N1 --> N2[diagnose_rca]
    N2 --> N3{policy_gate}
    N3 -->|AUTO| N4[execute_remediation]
    N3 -->|MANUAL_REVIEW| N5[finalize]
    N3 -->|APPROVAL_REQUIRED| I[[interrupt: durable park]]
    I -.->|POST /api/v1/execute resumes| N3
    N4 --> N5
    N5 --> E([END])
```

- **`correlate_and_retrieve`** — derives the `IncidentEvent` from the wire
  event, dedupes against the correlation window, and retrieves runbook chunks
  (FTS5, `rag/top_k`).
- **`diagnose_rca`** — grounded LLM prompt through the structured-output
  wrapper (`complete_structured`), citation validation (D5), best-effort
  incident ingest into openwindow.
- **`policy_gate`** — the deterministic D8 decision table. `AUTO` routes to
  execution; `MANUAL_REVIEW` routes to finalize; `APPROVAL_REQUIRED` calls
  `interrupt()` and parks the graph at a durable checkpoint after writing the
  approval row (D4).
- **`execute_remediation`** — invokes the frozen whitelisted action through
  the in-process MCP tool handler (single invocation path, D6), writing an
  attempt under the operation.
- **`finalize`** — composes the authoritative ROI v2 report and attempts the
  checked write-back to openwindow.

### Subsystems mapped to code

| Concern | Module |
|---|---|
| Graph wiring + state | `graph/workflow.py`, `graph/state.py` |
| Node bodies (the five stages) | `graph/nodes.py` |
| Runbook RAG — FTS5 index, chunking, citation validation | `rag/index.py` |
| Corpus coverage lint (D5 precondition) | `rag/lint.py` |
| Markdown runbooks (the corpus) | `rag/runbooks/*.md` |
| MCP tool registry + streamable-HTTP adapter | `tools/` (`mcp_adapter.py`) |
| Policy decision table (D8) | `policy.py` |
| ROI v2 (D10) | `roi.py` |
| Durable store — SQLite: operations, approvals, checkpoints | `store/` (`db.py`, `operations.py`, `approvals.py`) |
| FastAPI surface + MCP mount | `api.py` |
| CLI | `cli.py` |
| Configuration — the single model-id source (D1) | `config.py` |

---

## Approvals workflow (dashboard → execution)

1. `POST /api/v1/analyze` drives the graph. If `policy_gate` returns
   `APPROVAL_REQUIRED`, the graph `interrupt()`s and an `approval_requests`
   row is written with a TTL (`SENTINEL_APPROVAL_TTL_MINUTES`, default 30).
2. The **approval queue** — openwindow's `/dashboard/approvals/` — is the
   **sole decision surface**. It polls `GET {sentinel}/api/v1/approvals?status=PENDING`
   and renders each pending item (action, risk class, confidence, citations,
   dry-run preview).
3. Approving or rejecting posts to Sentinel's `POST /api/v1/execute`
   **server-side** (openwindow's proxy builds `{thread_id, approved,
   approved_by, note}`; the browser never talks to Sentinel directly). The
   execute path is **claim-first**: one conditional claim records the decision,
   the graph resumes only when the claim landed, and the gate then verifies
   the claimed row — it never re-decides. Expiry is enforced by the claim
   against the DB row, never against the checkpoint.
4. `POST /api/v1/execute` answers one of six lifecycle outcomes:
   `EXECUTED | REJECTED | EXPIRED | ALREADY_DECIDED | NOT_FOUND |
   IN_PROGRESS` (always HTTP 200 for a valid body — never-5xx posture).
5. **Acknowledge** (`POST /api/v1/approvals/{thread_id}/acknowledge`) records
   manual handling as a terminal `ACKNOWLEDGED` state without resuming the
   graph (the incident is left untouched).
6. **Reconcile / retry** operate on the durable Operation Record:
   `reconcile` proves an outcome against live target telemetry; `retry`
   re-invokes the frozen action as attempt N+1 under the same operation.

---

## Policy decision table (D8)

Evaluated by `policy.decide_policy` — a pure function of the RCA plus the
action whitelist. First match wins; the table ends in an explicit fail-safe
default. The whitelist **is** the risk map:

| Action | Risk class | Notes |
|---|---|---|
| `flush_cache` | `low` | whitelisted, auto-executable |
| `reset_pool` | `high` | affects shared pool state — always approval |

| # | Condition | Outcome |
|---|---|---|
| 1 | action not in whitelist | `MANUAL_REVIEW` |
| 2 | `reset_pool` (high risk) | `APPROVAL_REQUIRED` |
| 3 | RCA is a fallback | `MANUAL_REVIEW` |
| 5 | confidence < `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` | `APPROVAL_REQUIRED` |
| 6 | whitelisted low-risk + confidence ≥ threshold + ≥1 verified runbook citation | `AUTO` |
| 7 | fail-safe default (e.g. zero citations) | `MANUAL_REVIEW` |

Row 4 ("all runbook citations failed") is not gate-evaluable — the validator
drops failed citations upstream (`diagnose_rca` forces `manual_review`), so an
all-failed RCA arrives as row 1. Row 3 is ordered before the confidence row
because a fallback reports confidence 0.0. Zero citations land on row 7, never
`AUTO` (D8's closed hole).

---

## API reference

Base URL `http://127.0.0.1:8001`. Never-5xx posture: schema-invalid bodies get
422 (FastAPI), malformed input gets 400, and every lifecycle result rides a 200.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness + state flags (see below) |
| `POST` | `/api/v1/analyze` | Run the graph on an event — the only entry point |
| `POST` | `/api/v1/execute` | Approve/reject a pending approval (HITL gate) |
| `GET` | `/api/v1/approvals` | List approval rows (`?status=` comma-separated, default `PENDING`) |
| `POST` | `/api/v1/approvals/{thread_id}/acknowledge` | Record manual handling |
| `GET` | `/api/v1/operations` | List durable operations (`?status=`) |
| `GET` | `/api/v1/operations/{operation_id}` | Operation detail + full attempt list |
| `POST` | `/api/v1/operations/{operation_id}/reconcile` | Run the action's reconcile handler |
| `POST` | `/api/v1/operations/{operation_id}/retry` | Re-invoke the frozen action (attempt N+1) |
| `GET` | `/api/v1/executions` | List handler invocations (`?status=`, `?since=`, `?operation_id=`) |
| `POST` | `/api/v1/rag/reindex` | Force a wholesale RAG index rebuild |
| `*` | `/mcp` | MCP streamable-HTTP tool surface |

### `GET /health`

```json
{
  "status": "ok",
  "model": "Qwen4-35B-A3B-oQ4e-mtp",
  "model_served": true,
  "graph": true,
  "mcp_mounted": true,
  "rag_chunks": 42,
  "rag_index_by_source": {"runbook": 4, "...": 0},
  "pending_approvals": 0,
  "operations_unknown": 0
}
```

The lifespan fail-fasts if the configured model is not served, so a booted app
always passes preflight; `model_served` exists for the contract and dashboards.
`rag_index_by_source` surfaces per-source chunk counts so a build-time
degradation stays visible.

### `POST /api/v1/analyze`

Request — the exact field set person-api's error reporter posts (all fields
optional; missing keys are tolerated):

```json
{
  "service": "person-api",
  "method": "GET",
  "path": "/api/v1/workers",
  "status_code": 504,
  "timestamp": "2026-12-11T00:00:00Z",
  "request_id": "...",
  "trace_id": "...",
  "span_id": "...",
  "error_detail": "TimeoutError: query timed out"
}
```

Response (`AnalyzeResponse`) — `analysis_id` (= `thread_id`), `incident_id`
(null when ingest failed), `root_cause`, `confidence`, `reasoning`,
`citations` (each with a `verified` flag set by D5 validation), `recommended_action`,
`dry_run`, `policy_mode` (`AUTO | APPROVAL_REQUIRED | MANUAL_REVIEW`),
`approval` (non-null iff `APPROVAL_REQUIRED`), `execution` (non-null iff `AUTO`),
`fallback` / `fallback_reason`, `roi`, `degraded`. A malformed `timestamp` 400s
before the graph runs; every LLM failure rides the graph's fallback path.

### `POST /api/v1/execute`

Request (replaces v1's `{incident_id, dry_run_payload}`):

```json
{
  "thread_id": "incident-...",
  "approved": true,
  "approved_by": "operator-name",
  "note": "optional, <=1000 chars"
}
```

Response (`ExecuteResponse`) — `status` (one of the six lifecycle outcomes),
`operation_id`, `operation_status`, `execution`, `detail`.

### `GET /api/v1/approvals`

Envelope `{"approvals": [ApprovalItem, ...]}` ordered by `created_at` asc. Each
item carries `thread_id`, `service`, `action`, `risk_class`, `confidence`,
`rca_summary`, `citations`, `dry_run`, `runbook_risk_hint` (shown to the
approver, never a routing input), `expires_at`, plus terminal-decision fields
(`status`, `decided_at`, `approved_by`, `note`) the decision-history view polls.

### `GET /api/v1/executions`

Envelope `{"executions": [ExecutionRead, ...]}` — v1's field set **frozen**
(`incident_id`, `status`, `timestamp`, `dry_run`) plus additive v2 fields
(`execution_id`, `thread_id`, `mode`, `model`, `operation_id`, `attempt_no`,
`action`, `target`, `duration_ms`). The frozen contract is the field set, not
the values.

### `POST /api/v1/rag/reindex`

Response `{"docs": int, "chunks": int, "sources_failed": [...]}`. Best-effort
per source — a failed source surfaces in `sources_failed`, never as an error
status (a degraded corpus is never a 5xx).

### `/mcp`

The MCP streamable-HTTP tool surface, mounted last so Sentinel's own routes win
path precedence. Localhost-only: foreign `Host` headers get 421.

---

## CLI

`python -m aiops_sentinel <command>` — exit codes: 0 success, 1 guarded
refusal, 2 runtime failure. The module scope is stdlib-only; the graph stack is
lazy-imported inside each command body.

| Command | Arguments | Purpose |
|---|---|---|
| `preflight` | — | Validate the configured model is served (exit 0/1) |
| `reindex` | — | Force a wholesale RAG index rebuild (exit 0/2) |
| `analyze` | `--file <path>` | Run the graph on a real event file; print terminal state + `thread_id` |
| `approvals` | `--status <csv>` | List approval rows (default `PENDING`) |
| `acknowledge` | `--thread <id> --by <name> [--note <text>]` | Record manual handling |
| `reconcile` | `--operation <id>` | Run the action's reconcile handler against the target |
| `retry` | `--operation <id>` | Re-invoke the frozen action under the same operation |

---

## Configuration (`SENTINEL_*`)

Every knob has its design default in `config.py` (`Settings`,
`env_prefix="SENTINEL_"`). This module is the **only** place the model-id string
may appear in the repo (D1). The launch script exports nothing — Settings
defaults win; override per-knob with the env var below.

| Variable | Default | Description |
|---|---|---|
| `SENTINEL_QWEN_MODEL` | `Qwen4-35B-A3B-oQ4e-mtp` | Model served by the local endpoint (D1) |
| `SENTINEL_QWEN_BASE_URL` | `http://127.0.0.1:8000/v1` | OpenAI-compatible endpoint |
| `SENTINEL_QWEN_API_KEY` | `1234` | Local omlx dummy key — never a real credential |
| `SENTINEL_HOST` | `127.0.0.1` | Loopback bind (M1) |
| `SENTINEL_PORT` | `8001` | Listen port |
| `SENTINEL_LLM_TIMEOUT_SECONDS` | `30.0` | Structured-output wrapper budget (D7) |
| `SENTINEL_LLM_REPAIR_RETRIES` | `1` | JSON repair retries (D7) |
| `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` | `0.6` | Auto-approve floor (D8); certify runs `1.1` to force the approval path |
| `SENTINEL_APPROVAL_TTL_MINUTES` | `30` | Approval rows expire after this (D4) |
| `SENTINEL_TOOL_TIMEOUT_SECONDS` | `10.0` | Per-attempt side-effect budget; timeout → `UNKNOWN` (D14) |
| `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` | `15.0` | httpx client timeout; boot refuses unless strictly > `SENTINEL_TOOL_TIMEOUT_SECONDS` (v11 M-1) |
| `SENTINEL_EXECUTION_RETENTION_DAYS` | `30` | Startup retention sweep (D9) |
| `SENTINEL_THREAD_RETENTION_DAYS` | `7` | Startup retention sweep (D9) |
| `SENTINEL_RAG_TOP_K` | `5` | Runbook retrieval depth (D5) |
| `SENTINEL_CORRELATION_WINDOW_SECONDS` | `10` | Dedupe window on ingest |
| `SENTINEL_STATE_DB_PATH` | `state/sentinel.sqlite` | SQLite file for app state + LangGraph checkpoints (D4/D9) |
| `SENTINEL_OPENWINDOW_URL` | `http://127.0.0.1:8003` | Incident ingest + ROI write-back target |
| `SENTINEL_PERSON_API_URL` | `http://127.0.0.1:8002` | Telemetry source for `get_service_telemetry` |

---

## Model single-source-of-truth and swap procedure (D1)

The model id lives in exactly one place — the `Settings` default in
`config.py`, surfaced as `SENTINEL_QWEN_MODEL`. The integration harness and
certify **never pin a model**: they import the Settings default and verify the
endpoint serves exactly that id. Swap the model by setting `SENTINEL_QWEN_MODEL`,
never by editing code.

**One model at a time.** The local omlx server serves a single model; loading a
different model **evicts** the currently-loaded one from the serving slot. To
certify against a different model, the omlx-side must load that model, which
displaces `Qwen4-35B-A3B-oQ4e-mtp` — after which Sentinel's pinned model is no
longer served and the rest of the stack degrades to its fallback path. Run a
different-model certification from a **dedicated session** so the eviction is
intentional and your normal inference path is not competing for the same slot;
reload the pinned model afterwards to restore the default stack.

---

## Testing & the scoped no-mock claim (D12)

The zero-mock claim is **scoped in writing**, not absolute:

- **`integration/` and `scripts/certify.py` are mock-free by construction** —
  real subprocesses, real HTTP, real PostgreSQL, real LLM, real checkpointer
  file, real MCP protocol in-process.
- **Unit tests may inject deterministic doubles — but via protocol injection**
  (e.g. a `StructuredLLM` stub passed to the graph factory, an
  `httpx.MockTransport` injected through a settings seam), never
  `unittest.mock.patch` of internals. Everything a test doubles is a constructor
  argument; no test reaches into privates.

`certify.py` runs with `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` for its HITL
proof — a configuration knob, not a mock — and records the model id and
threshold in the evidence block so every verdict is attributable. Test counts
are not restated here; they live in the runner output.

---

## Running

From the repo root, `./scripts/launch_sentinel_ops.sh` starts the stack
(person-api `:8002`, sentinel `:8001`, openwindow `:8003`), each bound to
`127.0.0.1`, waiting for a 200 from each health endpoint before starting the
next. Sentinel exports **no** env vars — Settings defaults win. Health probe:
`http://127.0.0.1:8001/health`. Stop with `./scripts/kill_sentinel_ops.sh`.