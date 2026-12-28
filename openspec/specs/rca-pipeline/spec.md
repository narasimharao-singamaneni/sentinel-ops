# rca-pipeline Specification

## Purpose
The live root-cause-analysis pipeline: when a production-style error occurs in person-api, it is automatically reported to Sentinel, analyzed with the local LLM grounded in runbook knowledge, and delivered as a structured, cited incident to the openwindow Control Desk — with a per-incident time-saved ROI that is computed from an exact, runbook-metadata-driven, auditable model.

## Requirements

### Requirement: Sentinel health endpoint
Sentinel SHALL expose `GET /health` returning HTTP 200 when the service is ready. This endpoint is the readiness signal used by the live test harness. The response body SHALL report current state: `status`, `model` (the configured model id), `model_served` (whether the LLM endpoint currently serves that model), `graph` (`"ok"` when the compiled workflow is available), `mcp_mounted` (bool), `rag_chunks` (int), `rag_index_by_source` (per-source chunk counts — runbooks, chaos signatures, historical resolutions — so best-effort index degradation stays visible), `pending_approvals` (int), and `operations_unknown` (int — operations awaiting reconciliation; a non-zero value is a visible state, not a silent one).

#### Scenario: Health reports readiness
- **WHEN** the Sentinel service is up and accepting requests
- **THEN** `GET /health` returns 200 with the full state body

#### Scenario: Unreconciled operations are visible
- **WHEN** operations exist in UNKNOWN status awaiting reconciliation
- **THEN** `GET /health` reports a non-zero `operations_unknown`

### Requirement: Automatic error event reporting
person-api SHALL report a structured error event to the Sentinel analyze endpoint when a request completes with a 5xx status or an unhandled exception occurs. The reporter MUST NOT report 4xx responses. The original response MUST be sent before the reporter awaits the Sentinel response; reporting MUST run as a background task after response completion and MUST NOT block, delay, alter, or fail the original response. The background reporting task MUST use a 30-second timeout. Reporting failures, timeouts, and transport errors MUST be logged and swallowed. Reporting MUST NOT retry in v1. When the Sentinel URL is not configured, reporting MUST be a complete no-op with zero outbound connections, and the API MUST behave exactly as before.

#### Scenario: 5xx response is reported after the response is sent
- **WHEN** a request to person-api completes with a 503 status and a Sentinel endpoint is configured
- **THEN** the client receives the 503 response before the reporter awaits the Sentinel response
- **AND** the error event is delivered to the analyze endpoint by the background task afterwards

#### Scenario: 4xx responses are never reported
- **WHEN** a request fails with a 4xx status (e.g. 404 or 400)
- **THEN** no error event is sent to Sentinel

#### Scenario: Reporting timeout does not affect later requests
- **WHEN** the Sentinel endpoint stops responding and the 30-second reporting timeout expires
- **THEN** the timeout is logged and swallowed, no retry is attempted, and subsequent requests are unaffected

#### Scenario: Unconfigured reporting is a no-op
- **WHEN** the Sentinel URL environment variable is unset and a request fails with 5xx
- **THEN** the API returns the 5xx response normally and zero outbound connections are attempted

### Requirement: Error event structure
Every reported error event SHALL contain: `service`, `method`, `path`, `status_code`, `timestamp`, `request_id`, `trace_id`, `span_id`, `error_detail`. All timestamps MUST be ISO-8601. The field set SHALL remain byte-compatible with the v2 `AnalyzeRequest` schema (all fields optional; the normalizer tolerates missing keys as v1 did). Sentinel's correlate stage SHALL derive the incident's endpoint from `path` and its error signature from the exception name in `error_detail`; when `trace_id` is absent or blank, a synthetic trace id SHALL be generated and its synthetic origin recorded.

#### Scenario: Failure event carries real trace identity
- **WHEN** a request fails with a 5xx status and is reported
- **THEN** the event's `trace_id` equals the OTel trace id of that failed request, `request_id` equals the request's `X-Request-ID` response header, `timestamp` is ISO-8601, and the derived endpoint is the request path

### Requirement: Sentinel analyze endpoint
Sentinel SHALL expose `POST /api/v1/analyze` that is synchronous and accepts a structured JSON error event. Invalid JSON, an empty unparseable body, or otherwise invalid analyze input MUST return a 4xx status, never a 5xx (422 only for schema-invalid request bodies). When a structured event is missing `trace_id`, analyze MUST still succeed using a synthetic trace id, and the synthetic origin MUST be recorded. The request field set SHALL remain byte-compatible with the person-api error reporter's payload (`service`, `method`, `path`, `status_code`, `timestamp`, `request_id`, `trace_id`, `span_id`, `error_detail` — all optional, v1's tolerance for missing keys preserved); v1's raw-log-text acceptance is dropped (JSON-only — an acceptance narrowing with no production consumer, since the reporter always posts JSON). Analyze returns HTTP 200 with the flat `AnalyzeResponse` shape:

```json
{
  "analysis_id": "string (= thread_id)",
  "incident_id": "string | null",
  "root_cause": "string",
  "confidence": 0.0,
  "reasoning": "string",
  "citations": [],
  "recommended_action": "string",
  "dry_run": {},
  "policy_mode": "AUTO | APPROVAL_REQUIRED | MANUAL_REVIEW",
  "approval": {"required": true, "expires_at": "..."} ,
  "execution": {},
  "fallback": false,
  "fallback_reason": "llm_unavailable | timeout | validation_failed | null",
  "roi": {},
  "degraded": false
}
```

v1's envelope (`{incident_id, ingested, duplicate, rca: {...}, roi}`) is replaced: `incident_id` is kept as an additive correlation handle (null when the openwindow push failed); ingest state is observable out-of-band (openwindow incidents + the operations endpoint). `approval` is non-null only when `policy_mode` is `APPROVAL_REQUIRED`; `execution` is non-null only for `AUTO` (executed inline). On fallback, `root_cause` is the fallback marker, `confidence` is 0.0, and `fallback_reason` carries the reason. ROI follows the v2 shape (see Per-incident ROI time saved). The service MUST NOT return 5xx for bad input or LLM failure. Unexpected internal faults (a node crash, a store fault, any exception not already mapped to a lifecycle outcome) SHALL be contained by an app-level exception handler: the caller receives HTTP 500 with a structured JSON error body carrying a stable generic detail and the request id, the full traceback is logged server-side, and no traceback or internal detail is ever returned to the caller. The never-5xx guarantee covers bad input and LLM failure; internal faults are contained and observable, not impossible.

#### Scenario: Error event returns complete RCA
- **WHEN** a valid error event is POSTed to analyze with the LLM reachable
- **THEN** the response is 200 with the full flat shape: non-empty `root_cause`, `confidence` in 0.0–1.0, `citations`, a `dry_run` payload, `policy_mode`, and `roi`

#### Scenario: Raw log string is accepted
- **WHEN** a plain-text log line is POSTed to analyze
- **THEN** the response is a 4xx and the service does not return 5xx — v2 is JSON-only; v1's raw-log acceptance is deliberately dropped (the person-api error reporter always posts JSON, so no production consumer posts raw text)

#### Scenario: Invalid input returns 4xx not 5xx
- **WHEN** a request to analyze contains invalid JSON or an empty unparseable body
- **THEN** the response status is a 4xx and the service does not return 5xx

#### Scenario: Missing trace id uses a recorded synthetic id
- **WHEN** a structured error event without `trace_id` is POSTed to analyze
- **THEN** analyze succeeds (200) using a synthetic trace id and the synthetic origin is recorded

#### Scenario: Policy fields accompany every response
- **WHEN** analyze completes for any outcome
- **THEN** the response carries `policy_mode`; `approval` is non-null only for `APPROVAL_REQUIRED`; `execution` is non-null only for `AUTO`

#### Scenario: Duplicate suppression is reported
- **WHEN** an error event identical (within the dedupe window) to a previously analyzed event is POSTed again
- **THEN** the response is 200 and openwindow contains exactly one incident for that evidence (suppression happens at ingestion, out-of-band from the analyze response — the v2 envelope carries no `ingested`/`duplicate` flags)

#### Scenario: Unexpected fault is contained, not leaked
- **WHEN** a graph node raises an unexpected exception during analyze (one not mapped to a lifecycle outcome or fallback)
- **THEN** the response is a 500 with a structured JSON body carrying a generic detail and the request id, the response text contains no traceback, and the full traceback is recorded in the server log

### Requirement: RCA response shape
The RCA output SHALL use the following shapes. Citations SHALL be objects of the form `{"kind": "trace" | "chunk" | "log", "ref": "string", "quote": "string | null", "verified": bool}`, where `verified` is set by the citation validator, never by the LLM, and `quote` is required for `kind: "chunk"` citations. The `dry_run` payload SHALL use the shape `{"action": "string", "target": "string", "preview": {}, "reversible": bool, "approval_id": "string | null"}`. If the LLM proposes a non-whitelisted action: the action MUST be `manual_review`, the policy outcome MUST be MANUAL_REVIEW, and the unauthorized action MUST NOT be returned. If the LLM returns malformed or schema-invalid output after the single repair retry: the structured wrapper's failure path MUST engage — the system returns the fallback RCA (`fallback: true`, `confidence` 0.0, `fallback_reason` set) and returns HTTP 200 (never 5xx).

#### Scenario: Fallback RCA degrades without failing
- **WHEN** the LLM endpoint is unreachable at call time
- **THEN** analyze returns 200 with `fallback: true`, `fallback_reason: "llm_unavailable"`, `confidence` 0.0, and `degraded: true`

#### Scenario: Fallback RCA keeps the full citation shape
- **WHEN** the LLM endpoint is unreachable at call time
- **THEN** the RCA carries at least one citation of kind `trace` whose `ref` equals the incident's trace id (v1's fallback-citation guarantee, in the v2 citation shape)

#### Scenario: Non-whitelisted action is replaced
- **WHEN** the LLM output proposes an action outside the remediation whitelist (`flush_cache`, `reset_pool`)
- **THEN** `recommended_action` is `manual_review`, the unauthorized action value appears nowhere in the response, and the policy outcome is MANUAL_REVIEW

#### Scenario: Malformed LLM output degrades to fallback with 200
- **WHEN** the LLM returns text containing no parseable JSON, or JSON failing the RCA schema, after the single repair retry
- **THEN** analyze returns 200 with the fallback RCA, `fallback: true`, and a `fallback_reason`

### Requirement: Grounded root cause analysis
RCA SHALL be generated by the LLM using runbook knowledge retrieved for the error class, and runbook citations SHALL reference indexed chunk ids with quotes that the citation validator checks against the chunk body (see Runbook RAG and verified citations). Trace-id citations SHALL pass through unchanged. Recommended actions MUST be validated against the remediation whitelist before return.

#### Scenario: Citation references the incident trace
- **WHEN** an RCA is generated for an error event with trace id T
- **THEN** at least one citation of kind `trace` has `ref` equal to T

#### Scenario: Runbook citations are validated, not trusted
- **WHEN** the LLM cites a chunk id that does not exist in the index, or quotes text absent from the chunk body
- **THEN** that citation is dropped, confidence is halved (logged), and no response entry presents it as verified

### Requirement: RCA ingestion push
On completion of the policy decision Sentinel SHALL push the incident to the openwindow ingest endpoint — the mounted Django route `POST /api/v1/incidents` (the unmounted ninja router duplicate is deleted by the deletion pass and is never targeted) — best-effort, from the policy gate after the outcome is decided and the approval row written (for APPROVAL_REQUIRED), and before the interrupt parks the thread, so every policy path lands the incident with its policy outcome attached. The pushed payload SHALL additively carry `policy_mode` (`AUTO | APPROVAL_REQUIRED | MANUAL_REVIEW`) and `policy_reason` (free text; null where the policy produced none) alongside the v2 RCA fields (root_cause, confidence, citations, raw_log, dry_run). The push SHALL fire only on the gate's initial entry — guarded by the absence of a prior approval or operation row for the `thread_id`, checked at node entry before any write of this execution — and SHALL be skipped on resume replay, because LangGraph re-executes an interrupted node from the top on `Command(resume=...)`; without the guard, an approval landing after the ingest dedupe window but within the approval TTL would create a duplicate incident. The pushed incident's `incident_id` correlation handle SHALL carry the openwindow incident id (the ingest response's `id`, stringified — v1's exact form); the endpoint's idempotency guard may answer `DUPLICATE_IGNORED` with the existing incident's id, which SHALL be handled identically. If the push fails, analyze SHALL still return 200 with the RCA, `incident_id` null, and the ROI write-back SHALL be `not_attempted` — there is no incident to write back to. The ROI's measured counters are graph-derived (see Per-incident ROI time saved); no ROI field is fabricated from tracker state or ingest-response timestamps.

#### Scenario: Successful push propagates incident identity
- **WHEN** analyze completes an RCA and openwindow accepts the incident
- **THEN** the analyze response carries openwindow's incident id as `incident_id`, the pushed incident stores its `policy_mode` and `policy_reason`, and the ROI write-back targets `POST /api/v1/incidents/{id}/roi` with the measured counters — no ROI field derives from the ingest response

#### Scenario: Pending-approval incident lands before the interrupt
- **WHEN** the policy gate decides APPROVAL_REQUIRED and writes the approval row
- **THEN** the incident is pushed with `policy_mode: "APPROVAL_REQUIRED"` before the thread interrupts, so the dashboard can show it while the approval is pending

#### Scenario: Resume replay does not re-push
- **WHEN** an APPROVAL_REQUIRED thread is resumed with `Command(resume=...)` and the policy gate node re-executes from the top
- **THEN** no second ingest push fires — the thread's prior approval or operation row is already present at node entry, so an approval landing after the ingest dedupe window but within the approval TTL creates no duplicate incident

#### Scenario: Ingest failure degrades ROI but not the RCA
- **WHEN** openwindow is unreachable during the push
- **THEN** analyze returns 200 with the RCA, `incident_id: null`, the ROI write-back is `not_attempted`, and no measured-time values are fabricated

### Requirement: Execute and executions endpoints
**BREAKING:** Sentinel SHALL expose `POST /api/v1/execute` accepting `{"thread_id": "string", "approved": bool, "approved_by": "string", "note": "string | null"}` — replacing v1's `{incident_id, dry_run_payload}` (openwindow's approval queue — the sole decision surface, its items carry the `thread_id` — flips in the same commit; the v1 incident-keyed approve view is retired). Approval rows are the authorization authority and operation records the outcome authority. The endpoint is the **sole writer of approval decisions**: it claims the decision with a single conditional UPDATE (`PENDING → APPROVED/REJECTED WHERE thread_id matches AND expires_at is in the future`), and resumes the thread only when the claim landed. A claim that updates zero rows triggers a follow-up read: no row → `NOT_FOUND`; already-decided row → `ALREADY_DECIDED`; PENDING but past `expires_at` → the row is marked EXPIRED and the outcome is `EXPIRED` — in every miss the handler is never invoked and the graph is never resumed. A `SUCCEEDED` operation short-circuits with the recorded result; a live `EXECUTING` operation returns `IN_PROGRESS` rather than starting a second handler invocation. Valid requests MUST return HTTP 200 with the lifecycle outcome:

```json
{
  "status": "EXECUTED | REJECTED | EXPIRED | ALREADY_DECIDED | NOT_FOUND | IN_PROGRESS",
  "operation_id": "string | null",
  "operation_status": "PENDING | EXECUTING | SUCCEEDED | FAILED | UNKNOWN | REJECTED | EXPIRED | ACKNOWLEDGED | null",
  "execution": {},
  "detail": "string"
}
```

Sentinel SHALL expose `GET /api/v1/executions` whose v1 field set (`incident_id`, `status`, `timestamp`, `dry_run`) is FROZEN (certify contract) — additive fields only: `execution_id`, `thread_id`, `mode`, `model`, `trace_id`, `operation_id`, `attempt_no`, `request_id`, `action`, `target`, `duration_ms`. Rows are execution attempts (one per actual handler invocation; status values `STARTED`/`SUCCEEDED`/`FAILED`/`UNKNOWN`); decision-level outcomes (REJECTED/EXPIRED) live on the operation record and are served by the operations endpoint. The frozen contract is the field set, asserted in tests — not the values (`dry_run` is false in v2, which executes for real). v1's query params are kept; `status`, `since`, and `operation_id` optional filters are added.

#### Scenario: Approval callback is acknowledged and recorded
- **WHEN** openwindow calls execute with an approved thread_id
- **THEN** the response is 200 with `status: "EXECUTED"`, the operation record is SUCCEEDED, and `GET /api/v1/executions` lists the attempt row with the frozen v1 field set present

#### Scenario: Re-execute never double-runs
- **WHEN** execute is called twice for the same thread (double-clicked approve)
- **THEN** the second call returns `ALREADY_DECIDED` with the recorded result attached, and the attempt count for that operation is unchanged

#### Scenario: Executions listing is deterministic
- **WHEN** executions have been recorded and `GET /api/v1/executions` is called
- **THEN** every row contains the v1 fields (`incident_id`, `status`, `timestamp`, `dry_run`) plus the additive v2 fields, and the listing is deterministic (ordered by timestamp) — v1's listing guarantee kept

### Requirement: LLM configuration
The LLM base URL, model, API key, and timeout SHALL be configurable via environment variables with the `SENTINEL_` prefix: `SENTINEL_QWEN_BASE_URL`, `SENTINEL_QWEN_MODEL`, `SENTINEL_QWEN_API_KEY`, `SENTINEL_LLM_TIMEOUT_SECONDS`. Defaults SHALL target the local OpenAI-compatible endpoint (`http://127.0.0.1:8000/v1`) with model `Qwen4-35B-A3B-oQ4e-mtp` — read from exactly one place (Sentinel's Settings; the model id string MUST NOT appear in any launch script, conftest, certify section, README command, or source file other than that default) — API key `1234` (the local omlx dummy key, never a real credential; real deployments source `SENTINEL_QWEN_API_KEY` from env) and a 30-second timeout. At startup Sentinel SHALL run a preflight check against the LLM's `/v1/models` and fail fast when the configured model is not served. All verification in this change uses the real LLM at that address only.

#### Scenario: Environment overrides defaults
- **WHEN** the service starts with `SENTINEL_QWEN_BASE_URL` and `SENTINEL_QWEN_API_KEY` set
- **THEN** LLM calls use those values (verified by a successful call against the configured endpoint)

#### Scenario: Unserved model fails preflight
- **WHEN** the configured model is not in the LLM endpoint's served-models listing at startup
- **THEN** startup preflight fails with a clear message naming the model and the available listing

### Requirement: Per-incident ROI time saved
On RCA completion the analyze response and the pushed incident SHALL include an `roi` object (computed at the finalize stage) containing at least: `{"manual_base_minutes": 0.0, "agent_seconds": 0.0, "tool_seconds": 0.0, "approval_wait_seconds": 0.0, "distinct_error_signatures": 0, "distinct_services": 0, "time_saved_minutes": 0.0, "adjustment_factors": {}, "writeback_status": "ok | failed | not_attempted", "outcome": "executed | rejected | expired | manual_review | not_executed"}`.
`manual_base_minutes` comes from the cited runbook's frontmatter (`manual_triage_base_minutes`, the v1 mechanism kept), summed per cited doc capped at the top citation only (avoiding double-count). If the top cited runbook lacks the field, the base SHALL fall back to 180, MUST NOT raise, and the fallback SHALL be recorded. There MUST NOT be a single hardcoded universal manual baseline; bases come from runbook metadata.
`agent_seconds` is the graph wall time measured from the moment an analyze entry point received the request (`received_at`, stamped server-side at entry by every analyze entry point — the HTTP endpoint and the CLI `analyze` command alike) to finalize — the event's own `timestamp` is never the measurement basis. A backfilled or manually-posted event carrying a stale or future stamp therefore reports honest processing time, not the stamp delta; for live events `received_at` equals the event instant within milliseconds, so live behavior is unchanged. `approval_wait_seconds` is `decided_at − created_at` from the approval row — measurable only on the APPROVAL_REQUIRED path; AUTO executions report 0 (correct, not missing). `distinct_error_signatures` and `distinct_services` SHALL be computed by the correlate node from the actual correlation window (v1 hardcoded both to 1, so its adjustment terms could never fire); the time-saved adjustment formula keeps v1's shape but receives these real values, and its confidence adjustment adds `60 × conf` minutes of credit — confidence-scaled, so conf 0.0 earns zero credit — replacing v1's `60 × (1 − conf)`, which paid a failed RCA for its failure.
The ROI write-back to openwindow (`POST /api/v1/incidents/{id}/roi`) MUST check the response status: one retry on 5xx/transport failure, then a structured log line and `writeback_status: "failed"`. ROI is never a reason to 5xx.
The `outcome` field is additive and derived at finalize from state the graph already carries: an execution record present yields `executed`; a claimed negative decision yields `rejected`; a MANUAL_REVIEW policy route yields `manual_review`; an APPROVAL_REQUIRED route reaching finalize with no claimed decision (including threads settled by the approval sweep) yields `expired`; any other path that produced no execution yields `not_executed`. `outcome` MUST NOT change any existing field: `time_saved_minutes` keeps computing with the same formula regardless of outcome — suppressing non-executed outcomes' savings is a presentation rule owned by consumers, never a computation change.

#### Scenario: Time saved is fully auditable
- **WHEN** an incident is generated with top-cited runbook base R, N distinct error signatures, M distinct services, and confidence C
- **THEN** the roi carries R as `manual_base_minutes`, the real N and M, `approval_wait_seconds` from the approval row (0 for AUTO), measured `agent_seconds` and `tool_seconds`, and `time_saved_minutes` from the v1-shape adjustment formula with the confidence-scaled credit `60 × C`

#### Scenario: Correlation counters are real
- **WHEN** an error event correlates with a window carrying 3 distinct error signatures across 2 services
- **THEN** the roi reports `distinct_error_signatures: 3` and `distinct_services: 2` — not hardcoded 1s

#### Scenario: Different error classes estimate differently
- **WHEN** two incidents with different top-cited runbooks (e.g. a pool-exhaustion base of 45 vs the 180 fallback base) are analyzed with identical signal counts and confidence
- **THEN** their `manual_base_minutes` values differ according to their runbooks' declared bases

#### Scenario: Missing runbook metadata falls back safely
- **WHEN** the top cited runbook has no `manual_triage_base_minutes` frontmatter
- **THEN** the base used is 180, no error is raised, and the fallback is recorded

#### Scenario: Write-back failure is visible, not silent
- **WHEN** the openwindow ROI write-back fails on the initial attempt and the one retry
- **THEN** `writeback_status` is `"failed"`, a structured log line is emitted, and the analyze response is still 200

#### Scenario: Failed ingestion nulls measured fields
- **WHEN** the openwindow ROI write-back fails or is never attempted (ingest failed — no incident to key on)
- **THEN** the roi's measured fields (`agent_seconds`, `tool_seconds`, `manual_base_minutes`) remain present — v1's null-the-numbers behavior is dropped; the failure is carried by `writeback_status` (`"failed"` / `"not_attempted"`), never by nulling measured values

#### Scenario: Stale stamp does not book hours of agent time
- **WHEN** an event timestamped hours in the past is analyzed
- **THEN** `agent_seconds` reflects the actual processing budget of the request (seconds, not hours), and `time_saved_minutes` is not driven strongly negative by the stale stamp

#### Scenario: CLI-invoked analysis stamps too
- **WHEN** the graph runs via the CLI `analyze` command instead of the HTTP endpoint
- **THEN** `received_at` is stamped at command entry and the ROI reports the same honest processing time the endpoint path produces — never a missing-value failure inside the ROI computation

#### Scenario: Zero-confidence RCA earns zero credit
- **WHEN** an RCA completes with confidence 0.0 (fallback or degenerate)
- **THEN** the adjustment factors carry zero confidence credit, and `time_saved_minutes` contains no credit term

#### Scenario: Executed incident reports the executed outcome
- **WHEN** remediation runs after a claimed approval
- **THEN** the roi carries `outcome: "executed"` and every other field is unchanged from the formula above

#### Scenario: Sweep-settled expired incident reports the expired outcome
- **WHEN** the approval sweep settles an expired approval and the thread reaches finalize
- **THEN** the roi carries `outcome: "expired"`, `agent_seconds` reflects the analysis work that actually ran, and `time_saved_minutes` is still computed by the same formula — presentation-side consumers suppress it, computation does not

#### Scenario: Rejected and manual-review outcomes are distinguished
- **WHEN** an incident's decision was claimed as rejected, or its action was routed to manual review
- **THEN** the roi carries `outcome: "rejected"` or `outcome: "manual_review"` respectively — never `executed`

### Requirement: Policy gate
Sentinel SHALL evaluate a deterministic policy — a pure function of (action risk class, RCA confidence, whitelist membership) with no I/O, no LLM, and no randomness — deciding `AUTO`, `APPROVAL_REQUIRED`, or `MANUAL_REVIEW`, first match wins:

| Condition | Outcome |
|---|---|
| action not in whitelist (`flush_cache`, `reset_pool`) | `MANUAL_REVIEW` |
| action's declared risk class is HIGH (per the `_ACTION_RISK` table — currently `reset_pool`, which affects shared pool state) | `APPROVAL_REQUIRED` |
| RCA fallback engaged (`fallback: true`) | `MANUAL_REVIEW` |
| all runbook citations failed validation | `MANUAL_REVIEW` |
| confidence below `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` (default 0.6), post-halving | `APPROVAL_REQUIRED` |
| whitelisted low-risk action, confidence ≥ threshold, and ≥1 verified runbook citation | `AUTO` |
| otherwise — any state the rows above do not match | `MANUAL_REVIEW` (fail-safe default) |

The HIGH-risk row SHALL consult the declared `_ACTION_RISK` table — never a hardcoded action name. Adding an action to the whitelist with a HIGH risk declaration MUST route it to `APPROVAL_REQUIRED` automatically; a whitelisted HIGH-risk action becoming silently AUTO-eligible is the failure mode this row exists to prevent. The AUTO row SHALL require at least one verified runbook citation: a degenerate RCA with zero citations MUST NEVER auto-execute. The two MANUAL_REVIEW override rows SHALL be evaluated before the confidence-threshold row (a fallback RCA reports confidence 0.0; an all-citations-failed RCA has its confidence halved — the overrides must not be swallowed by the threshold row). Runbook frontmatter `risk_class` is a hint surfaced to the approver, never a routing input. `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` SHALL be validated at config load: values ≤ 0.5 MUST refuse service startup with an error naming the halving invariant — any halved confidence is ≤ 0.5, so threshold > 0.5 is what guarantees citation-failure halving always demotes below threshold. For APPROVAL_REQUIRED outcomes the gate SHALL write the approval row insert-if-absent (keyed by `thread_id`, `ON CONFLICT DO NOTHING` — never `DO UPDATE`) with `expires_at`; AUTO outcomes SHALL synthesize an approval row (`status=AUTO_APPROVED, approved_by="policy"`) so the execution tool's server-side check has a uniform thing to validate. One lifecycle, one table, every execution authorized by a row.

#### Scenario: High-confidence whitelisted action auto-executes
- **WHEN** a whitelisted low-risk action has confidence ≥ threshold and ≥1 verified runbook citation
- **THEN** the policy outcome is AUTO, the action executes inline, and an AUTO_APPROVED approval row exists

#### Scenario: Zero citations never auto-execute
- **WHEN** an RCA reports confidence 0.9 with an empty citation list
- **THEN** the policy outcome is MANUAL_REVIEW via the fail-safe default row

#### Scenario: Gate re-execution is idempotent
- **WHEN** the policy gate's pre-interrupt behavior runs twice with identical state (LangGraph resume semantics)
- **THEN** the approval row count is unchanged, the operation row count is unchanged, and the payload is identical

#### Scenario: A second HIGH-risk action is table-routed, not hardcoded
- **WHEN** a whitelisted action other than `reset_pool` is declared HIGH in the `_ACTION_RISK` table and reaches the gate with high confidence and verified citations
- **THEN** the policy outcome is APPROVAL_REQUIRED — the table consult routes it, never the AUTO row

#### Scenario: A broken threshold refuses boot
- **WHEN** `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` is configured to 0.5 or lower
- **THEN** config loading raises with a message naming the halving invariant and the service does not start

### Requirement: Durable approvals and HITL resume
Pending approvals SHALL survive process restarts: the workflow SHALL pause via `interrupt()` at the policy gate with checkpoints persisted by a SQLite saver (`AsyncSqliteSaver` on the state file, WAL mode), and resume via an approved `Command` against the same thread. Approval rows SHALL follow the lifecycle PENDING → APPROVED / REJECTED / EXPIRED / ACKNOWLEDGED (plus AUTO_APPROVED), with `expires_at` from `SENTINEL_APPROVAL_TTL_MINUTES` (default 30). The decision is claimed by `POST /api/v1/execute` alone — a single conditional UPDATE (`PENDING → APPROVED/REJECTED WHERE thread_id matches AND expires_at is in the future`), so the TTL is enforced by the claim itself — and the gate NEVER writes the decision: on resume it SHALL verify the claimed row against the database, never against in-memory state. A row claimed APPROVED proceeds to execution; claimed REJECTED yields REJECTED; a resume with no claimed decision (stale or forged `Command`) yields the defensive EXPIRED outcome — the operation is expired through a guarded transition and no handler invocation occurs. A fourth terminal state, `ACKNOWLEDGED` (manual handling — the operator resolved the incident outside Sentinel or judged it not worth executing), SHALL be claimable only by `POST /api/v1/approvals/{thread_id}/acknowledge` with `{acknowledged_by, note}` — the same guarded conditional-UPDATE pattern, outcomes `ACKNOWLEDGED` / `NOT_FOUND` / `ALREADY_DECIDED` / `EXPIRED` all HTTP 200 (422 only for malformed bodies), 404/409 never used. Acknowledge NEVER resumes the graph (the parked thread stays in the checkpointer until its TTL sweep finds the row already terminal), NEVER touches the incident, and NEVER executes: the execute endpoint remains the sole writer of approve/reject claims, and acknowledge is a separate narrower writer that can only move a row to its third terminal state. The execution tool SHALL re-validate the approval row server-side (status APPROVED, not expired, action matches the approved dry run) before executing — the graph's in-memory state is never trusted alone. Startup retention prunes checkpoint threads older than `SENTINEL_THREAD_RETENTION_DAYS` (default 7) only when their approval row is settled — a PENDING thread's checkpoint is never pruned.

The approval lifecycle SHALL be completed by an approval sweep that runs once at service startup and periodically thereafter (interval from `SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS`, default 60 seconds; values ≤ 0 disable the periodic sweep, the startup pass still runs). The sweep settles expired decisions: a PENDING row whose `expires_at` is in the past SHALL be transitioned to EXPIRED through the same guarded conditional-UPDATE pattern, the matching operation record SHALL transition to EXPIRED through its guarded transition, and the parked thread SHALL be resumed with a synthetic negative decision (`approved: false`, a system decider identity, a TTL-expiry note) so the gate's defensive path drives the graph to finalize — the sweep never decides anything, the row decides, and no handler is ever invoked. The sweep SHALL also recover parked threads behind already-settled rows: a row in EXPIRED or ACKNOWLEDGED whose thread is still parked on the gate interrupt SHALL be resumed with the same synthetic decision (acknowledge never resumes, so the sweep is the only resumer for acknowledged threads); a thread whose row is APPROVED, REJECTED, or AUTO_APPROVED is never touched by the sweep. The sweep SHALL be idempotent: guarded transitions miss on re-run, threads already at a terminal graph state are skipped, and a failed resume is logged and retried on the next sweep. A decision arriving after the sweep has settled its row receives the same `ALREADY_DECIDED` / `EXPIRED` responses as before and NEVER resumes the thread.

#### Scenario: Approval survives restart
- **WHEN** an incident lands in APPROVAL_REQUIRED, the service process exits, a new process opens the same state file, and the operator approves
- **THEN** the thread resumes and the execution record exists with `mode: "approved"`

#### Scenario: Retention prune never kills a pending approval
- **WHEN** the startup retention prune runs while an approval row is PENDING (even past `SENTINEL_THREAD_RETENTION_DAYS`)
- **THEN** that thread's checkpoint survives the prune and can still resume

#### Scenario: Expired approval cannot execute
- **WHEN** a resume arrives for an approval row past its `expires_at`
- **THEN** the outcome is EXPIRED and no handler invocation occurs

#### Scenario: Forged resume is rejected server-side
- **WHEN** an execute arrives whose approval row is missing, expired, or action-mismatched, despite a valid-looking graph state
- **THEN** the call fails server-side and no handler invocation occurs

#### Scenario: Acknowledge settles a row without resuming
- **WHEN** acknowledge is posted for a PENDING, unexpired approval
- **THEN** the outcome is 200 `ACKNOWLEDGED` with the decider and timestamp recorded on the row, the graph is never resumed, the incident status is unchanged, and a later execute for the same thread returns `ALREADY_DECIDED`

#### Scenario: Expired approval is settled and its incident reaches a terminal lifecycle
- **WHEN** a PENDING approval row passes `expires_at` and the sweep runs
- **THEN** the row becomes EXPIRED, the operation record transitions to EXPIRED, the parked thread resumes through the gate's defensive path to finalize, the incident receives an ROI row with `outcome: "expired"`, and no handler is invoked

#### Scenario: Acknowledged incident's thread is settled by the sweep
- **WHEN** a row is ACKNOWLEDGED and its thread is still parked on the gate interrupt, and the sweep runs
- **THEN** the thread resumes through the defensive path to finalize without executing anything, and the incident receives an honest terminal ROI row

#### Scenario: Sweep re-runs are no-ops
- **WHEN** the sweep runs repeatedly over the same already-settled approval rows
- **THEN** the guarded transitions miss, threads already at a terminal graph state are skipped, and no duplicate state changes or resumes occur

#### Scenario: Late decision after a sweep cannot resume
- **WHEN** a decision arrives for a row the sweep has already settled
- **THEN** the endpoint returns the same `ALREADY_DECIDED` or `EXPIRED` response as before, and the decision never resumes the thread

### Requirement: Durable operation records
Each approved action SHALL have a durable Operation Record (`operation_id` — the stable identity across retries and restarts) separate from the record of each attempt (`execution_attempts` — one row per actual handler invocation). The operation SHALL be written write-ahead as EXECUTING before the handler runs; a handler timeout SHALL settle the operation as UNKNOWN with no automatic retry, for later reconciliation; reconciliation SHALL decide applied / not-applied before any retry, and a retry runs as a new attempt under the SAME `operation_id`. Every mutating action SHALL declare a `reconcile(operation)` handler on its registry entry that proves or disproves the outcome against the authoritative target's own state — in v2 **both** whitelisted actions declare one (`flush_cache` against person-api's cache telemetry, `reset_pool` against its pool telemetry, the `/api/v1/telemetry/{cache,pool}` endpoints); a handler whose counters cannot distinguish outcomes SHALL return unknown rather than invent proof, and an action with no declared handler leaves every timeout permanently MANUAL_REVIEW (the registry contract keeps that case defined for future actions). Re-invoking execute on a SUCCEEDED operation SHALL short-circuit with the recorded result (attempt count unchanged). `thread_id`, `trace_id`, and `request_id` are attributes of attempts, not of identity. Sentinel SHALL expose `GET /api/v1/operations` (read-only; `status` filter, e.g. `?status=UNKNOWN`) and `GET /api/v1/operations/{operation_id}` (operation + full attempt list + last reconciliation result). Retention: startup prune per `SENTINEL_EXECUTION_RETENTION_DAYS` (default 30).

The gate inserts the operation row PENDING write-ahead of any decision, so EVERY failure path that completes without a handler invocation SHALL settle the row to a terminal status before returning degraded — a guarded conditional UPDATE (`WHERE thread_id = ? AND status = 'PENDING'`, no-op when the row is absent or not PENDING): pre-write refusals settle `REJECTED` (action not whitelisted, approval mismatch) or `EXPIRED` (approval TTL lapse). Both are terminal statuses the handler already treats as terminal-never-resurrected; the handler was never invoked, so there is no side-effect ambiguity and no reconciliation need — queueing UNKNOWN for a refused execution would misreport it. Post-write paths are unchanged: timeout → UNKNOWN, handler error → FAILED. No completed analysis may leave a PENDING operation behind: prune deletes settled rows only, the crash sweep touches EXECUTING/STARTED only, and the reconcile queue polls UNKNOWN only, so an unsettled PENDING is otherwise immortal and the ledger diverges permanently from the approval side. The action whitelist SHALL be a single constant owned by the policy module and imported by the execution handler — two lists that can diverge are a guaranteed orphan generator (the gate would create an operation for an action the handler refuses).

#### Scenario: Crash mid-side-effect leaves a reconcilable UNKNOWN
- **WHEN** the handler dies after the write-ahead EXECUTING write but before settling
- **THEN** the operation is UNKNOWN with its attempt row intact, visible via `GET /api/v1/operations?status=UNKNOWN`, and the startup sweep marks it

#### Scenario: Timeout reconciles before retry
- **WHEN** a handler exceeds `SENTINEL_TOOL_TIMEOUT_SECONDS` (default 10)
- **THEN** the attempt and operation settle UNKNOWN with no automatic retry; a later reconciliation proving non-application permits a retry as attempt 2 under the same operation_id

#### Scenario: Reconcile proves applied — no second run
- **WHEN** reconciliation determines that the UNKNOWN operation actually applied
- **THEN** the operation settles SUCCEEDED with no second attempt

#### Scenario: Pre-write refusal settles the operation terminal
- **WHEN** `execute_remediation` refuses before invoking the handler (action not whitelisted, approval mismatch, or expired approval) after the gate inserted the operation PENDING
- **THEN** the operation settles REJECTED or EXPIRED (terminal), no reconciliation is queued, and `GET /api/v1/operations?status=PENDING` contains no row for that thread

#### Scenario: The whitelist has one source
- **WHEN** the policy gate whitelists an action for execution
- **THEN** the execution handler recognizes exactly the same action set — both read one imported constant owned by the policy module, and divergence between gate and handler is structurally impossible

### Requirement: Runbook RAG and verified citations
The runbook corpus SHALL be indexed for lexical retrieval (FTS5) with stable chunk ids (`sha256(doc_id + section + body)[:16]` — identical content yields identical ids across rebuilds). Every RCA runbook citation SHALL be validated: the chunk id exists in the index AND the quoted span appears in the chunk body. Hallucinated or drifted citations SHALL be dropped and confidence halved (logged); an RCA whose only runbook citations fail validation SHALL be downgraded to MANUAL_REVIEW (via the policy gate). Trace-id citations pass through unchanged. Retrieval queries SHALL be sanitized against FTS5-hostile signatures (hostile input crashes the matcher). The corpus SHALL satisfy a coverage precondition: every runbook's chunk set contains its canonical `error_signature` token(s) or ≥3 `symptom_keywords` — enforced as a corpus lint in the test suite (FTS5 whole-token matching makes a recall miss quiet and invisible otherwise). Sentinel SHALL expose `POST /api/v1/rag/reindex` (operator trigger; rebuilds the corpus from all sources, best-effort per source, returns `{docs, chunks, sources_failed}`), available also as a CLI command.

#### Scenario: Chunk ids are stable across rebuilds
- **WHEN** the corpus is reindexed with unchanged content
- **THEN** every chunk id is identical to the previous build

#### Scenario: Hallucinated citation is dropped and confidence halved
- **WHEN** the LLM cites a chunk id absent from the index, or a quote not present in the chunk body
- **THEN** the citation is dropped, confidence is halved, and the response contains no verified entry for it

#### Scenario: Corpus signature lint guards coverage
- **WHEN** the corpus lint runs
- **THEN** every runbook passes (canonical signature tokens or ≥3 symptom keywords present in its chunk set), and a failing runbook fails the suite

### Requirement: MCP tool surface
Sentinel SHALL expose its capabilities as MCP tools mounted at `/mcp` (streamable HTTP, localhost-only — non-localhost Host headers rejected with 421) and SHALL invoke them in-process through the SDK's client as the single invocation path (no second code path to the handlers). The tool set: `get_trace_context(trace_id)`, `get_service_telemetry(service)`, `query_runbook(query, k)`, `list_recent_incidents(window_seconds)`, `build_dry_run(action, target)`, `execute_remediation(action, target, approval_id)`. Every tool's return annotation SHALL be a Pydantic model — never a bare `dict` (a bare annotation yields `structured_content=None` even on success). Tool errors SHALL surface as `is_error=True` results with a readable message and `structured_content=None`; callers SHALL inspect `is_error` first, route to a lifecycle outcome, and never raise through the graph. `execute_remediation` SHALL re-validate the approval row server-side, own the operation record (write-ahead EXECUTING, timeout → UNKNOWN, idempotency short-circuit), and reject non-whitelisted actions with a ToolError. There SHALL be no separate audit-write tool — `record_execution` does not exist (attempts are written inside the execution tool's operation transaction; a second writer to the same records is rejected by design).

#### Scenario: Read tool works over the real protocol
- **WHEN** a tool is called through the in-process MCP client — and one read tool additionally over the HTTP mount (real uvicorn on an ephemeral localhost port)
- **THEN** the call returns schema-validated structured content matching the Pydantic return model

#### Scenario: Non-whitelisted action is rejected server-side
- **WHEN** `execute_remediation` is called with an action outside the whitelist
- **THEN** the result is `is_error=True` with the ToolError message, and no operation record is created

#### Scenario: Tool error routes to a lifecycle outcome
- **WHEN** a tool raises ToolError mid-execute (live EXECUTING conflict or any server-side rejection)
- **THEN** the node returns a lifecycle outcome, the graph completes, and the endpoint answers 200 — never a crash from validating `structured_content` off an error result

### Requirement: Structured LLM wrapper
Every LLM call SHALL go through a single wrapper mediating the protocol: an unconstrained chat completion against the local endpoint — no `response_format`; the protocol-level structured-output guarantee is WITHDRAWN because the serving engine's constrained-decoding path degenerates on real-size prompts — with the target schema delivered IN BAND as part of the conversation, since withdrawing the protocol constraint removes the only channel through which the model otherwise learns the expected shape — extraction of the first complete, valid JSON object from the assistant content (markdown fences stripped; the scan SHALL take the first complete object, never a greedy span across multiple blocks), Pydantic validation of the extracted text as the sole structural guarantee, and exactly one repair retry. Placeholder RCA content — `root_cause` or `reasoning` that is empty/whitespace-only or the literal `"..."` — SHALL fail validation and trigger the repair retry. Both fields SHALL also carry the same shape cap (`max_length=2000`), so schema-valid-but-runaway output (e.g. a repetition loop) fails validation and triggers the repair retry — the cap is a shape boundary, never a content judgment. Any failure at any layer SHALL raise the wrapper's single exception (`LLMUnavailable`, reason `llm_unavailable` | `timeout` | `validation_failed`), which every node maps to its documented fail-closed fallback. The wrapper SHALL be the only code that touches the LLM HTTP response, making never-5xx structural: malformed choices, unparseable content, and schema-invalid output are caught at the wrapper boundary, never as unhandled exceptions in nodes. The wrapper SHALL validate response element types before field access: a `choices` element that is not an object, or a `message` that is not an object, SHALL raise `LLMUnavailable` (reason `llm_unavailable`) — no transport-shaped response may raise any other exception class (e.g. `AttributeError`) toward callers. Decoding SHALL use `temperature=0` (greedy) so RCA text is byte-stable for openwindow's dedupe window.

#### Scenario: Every exception class produces a 200 fallback
- **WHEN** the LLM is configured to raise each exception class the wrapper catches (including the empty-choices case that broke v1)
- **THEN** each produces an HTTP 200 fallback response with the matching `fallback_reason`, never a 5xx

#### Scenario: One repair retry, then fallback
- **WHEN** the first LLM response fails schema validation
- **THEN** exactly one repair retry is attempted, and a second failure raises LLMUnavailable with reason `validation_failed`

#### Scenario: Non-dict response elements map to fallback
- **WHEN** the LLM server returns a response whose `choices` element is not an object (e.g. `{"choices": ["oops"]}`) or whose `message` is not an object (e.g. `{"choices": [{"message": "oops"}]}`)
- **THEN** the wrapper raises LLMUnavailable with reason `llm_unavailable` and the node produces its 200 fallback — never an AttributeError, never a 5xx

#### Scenario: The request carries the schema in band
- **WHEN** any structured completion is requested
- **THEN** the request conversation includes the target JSON schema ahead of the caller's messages, and the schema rides through the repair retry unchanged — the first attempt is never structurally dependent on the repair turn to learn the shape

#### Scenario: Fenced, bare, and prose-wrapped JSON all parse
- **WHEN** the LLM returns a valid JSON object wrapped in a ```json code fence, returned bare, or embedded in leading prose
- **THEN** the wrapper extracts the JSON object, validates it against the schema, and returns the model output unchanged in meaning — fence and prose are presentation, not contract

#### Scenario: First complete JSON object wins
- **WHEN** the assistant content contains multiple JSON objects (or a `{` inside prose before the real object)
- **THEN** the wrapper uses the first COMPLETE, valid JSON object — never a greedy span joining two blocks, and never a fragment

#### Scenario: Placeholder RCA content triggers the repair retry
- **WHEN** the first LLM response carries a `root_cause` or `reasoning` that is empty, whitespace-only, or the literal `"..."`
- **THEN** validation fails, the repair retry fires, and a second degenerate response raises LLMUnavailable with reason `validation_failed` — placeholder output can never ride through as a valid RCA

#### Scenario: Schema-valid repetition loops trigger the repair retry
- **WHEN** the first LLM response carries a `root_cause` or `reasoning` that passes the placeholder check but exceeds the 2000-character shape cap (e.g. a repetition loop)
- **THEN** validation fails, the repair retry fires, and a second runaway response raises LLMUnavailable with reason `validation_failed` — degenerate text never reaches the dashboard or the approval queue

#### Scenario: Truncated JSON triggers the repair retry
- **WHEN** the assistant content is cut off mid-object (no complete JSON object exists)
- **THEN** extraction fails, the repair retry fires, and a second truncated response raises LLMUnavailable with reason `validation_failed`

### Requirement: Live LLM output probe
A standalone, mock-free probe SHALL exercise the production LLM path against the configured endpoint: a structured RCA completion using a fixed synthetic 503 incident and one runbook chunk from the live RAG index, assembled through a message builder pinned byte-for-byte against the production prompt assembly (`nodes._build_messages`) by a shape-parity test. It SHALL verify parseable, non-placeholder output and at least one chunk citation surviving citation validation, with no bypass or replay flags. Exit status SHALL distinguish success (0), degenerate output (1), unreachable server (2), and environment error (3), printing diagnostics; an unhandled probe failure (import error, code bug) SHALL exit 3 — exit 1 is reserved for "the server answered but the boundary rejected it". Diagnostics SHALL report both the model's raw confidence and the post-validation confidence the policy gate consumes (citation drops halve the latter).

#### Scenario: Probe passes against a healthy endpoint
- **WHEN** the configured LLM produces a valid RCA quoting the runbook chunk
- **THEN** the probe exits 0 and prints the proposed action and the verified citation quote

#### Scenario: Degenerate output fails loudly
- **WHEN** the endpoint returns placeholder or unparseable output for the synthetic incident
- **THEN** the probe exits 1 with diagnostics naming which check failed — distinct from any unreachable-server status

#### Scenario: Unreachable server is distinguished from bad output
- **WHEN** the configured endpoint is down or times out
- **THEN** the probe exits 2, never conflating an outage with degenerate output

#### Scenario: Missing runbook chunk is an environment error
- **WHEN** the live RAG index lacks any runbook chunk for the probe
- **THEN** the probe exits 3 and says so, rather than reporting a model failure

### Requirement: Incident raw-log consumption
Sentinel's two incident-history consumers — the incident-resolution corpus source (`rag/index.py`, the EXECUTED-incident knowledge docs) and the `get_trace_context` MCP tool (its trace-id-in-log search and `raw_log_excerpts`, which the trimmed poll payload left permanently empty) — SHALL obtain raw log text through openwindow's on-demand evidence endpoint `GET /dashboard/incidents/{id}/raw-log/` (the v8 wire path), NOT from the dashboard poll payload, whose light field set no longer carries `raw_log`. An incident whose raw log is null or retention-pruned SHALL degrade honestly: the consumer omits the excerpt (marked as unavailable, never fabricated) and still contributes the incident's other fields (root cause, target resource, status, confidence, timestamps) to the corpus doc or tool result. The evidence fetch is best-effort per incident: an unreachable endpoint or a 404 SHALL NOT fail the reindex, the corpus build, or the tool call — the incident is indexed or returned without its excerpt, and the fetch failure is logged.

#### Scenario: Live raw log rides into the corpus and the tool result
- **WHEN** an EXECUTED incident with a stored raw log is indexed or listed
- **THEN** the consumer fetches the log from the evidence endpoint and includes the truncated excerpt exactly as the pre-v8 behavior produced from the poll payload

#### Scenario: Pruned log degrades, never fabricates
- **WHEN** the referenced incident's raw log is null or pruned by retention
- **THEN** the corpus doc or tool result carries the incident without an excerpt (marked unavailable) and keeps every other field; no log text is invented

#### Scenario: Evidence endpoint unreachable does not fail the consumer
- **WHEN** the evidence endpoint is unreachable or 404s during a reindex or a `get_trace_context` call
- **THEN** the incident is still indexed or returned without its excerpt, the reindex or tool call succeeds, and the fetch failure is logged

### Requirement: Side-effect timeout budget

The configured `SENTINEL_TOOL_TIMEOUT_SECONDS` (default 10) SHALL be the effective per-attempt side-effect timeout. The shared HTTP client timeout SHALL be configurable via `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` (default 15.0) and SHALL be validated at config load: a value that does not strictly exceed the tool budget MUST refuse service startup naming both values — a silently capped budget is the misconfiguration this requirement exists to prevent.

#### Scenario: Boot refused when the client timeout does not cover the budget
- **WHEN** `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` is set at or below `SENTINEL_TOOL_TIMEOUT_SECONDS` — including raising the tool budget above the client timeout
- **THEN** the service refuses startup with an error naming both values and the invariant; the misconfigured service never runs

#### Scenario: A slow dependency consumes the full configured budget
- **WHEN** a side-effect target responds slower than `SENTINEL_TOOL_TIMEOUT_SECONDS` but within the client timeout
- **THEN** the attempt waits the full configured budget and settles UNKNOWN with an error naming `SENTINEL_TOOL_TIMEOUT_SECONDS` — not at an implicit client default, and not as a transport fault

### Requirement: Client-timeout classification

A client timeout that fires before a side effect confirms SHALL settle the attempt and operation UNKNOWN with reconcile-required wording, never a transport-fault misattribution: the outcome is unproven and reconciliation is required either way. The guarantee SHALL hold for any injected client, including one whose timeout does not cover the tool budget.

#### Scenario: An injected client with a sub-budget timeout is classified honestly
- **WHEN** an injected side-effect client's timeout fires at or below the tool budget before confirmation
- **THEN** the attempt and operation settle UNKNOWN with reconcile-required wording — never "transport fault" — and reconciliation is queued as for any timeout
