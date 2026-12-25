## MODIFIED Requirements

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

### Requirement: Structured LLM wrapper
Every LLM call SHALL go through a single wrapper mediating the protocol: `response_format: {"type": "json_schema", "strict": true}` against the local endpoint, Pydantic validation of the parsed content as a second layer, and exactly one repair retry. Any failure at any layer SHALL raise the wrapper's single exception (`LLMUnavailable`, reason `llm_unavailable` | `timeout` | `validation_failed`), which every node maps to its documented fallback. The wrapper SHALL be the only code that touches the LLM HTTP response, making never-5xx structural: malformed choices, unparseable content, and schema-invalid output are caught at the wrapper boundary, never as unhandled exceptions in nodes. The wrapper SHALL validate response element types before field access: a `choices` element that is not an object, or a `message` that is not an object, SHALL raise `LLMUnavailable` (reason `llm_unavailable`) — no transport-shaped response may raise any other exception class (e.g. `AttributeError`) toward callers. Decoding SHALL use `temperature=0` (greedy) so RCA text is byte-stable for openwindow's dedupe window.

#### Scenario: Every exception class produces a 200 fallback
- **WHEN** the LLM is configured to raise each exception class the wrapper catches (including the empty-choices case that broke v1)
- **THEN** each produces an HTTP 200 fallback response with the matching `fallback_reason`, never a 5xx

#### Scenario: One repair retry, then fallback
- **WHEN** the first LLM response fails schema validation
- **THEN** exactly one repair retry is attempted, and a second failure raises LLMUnavailable with reason `validation_failed`

#### Scenario: Non-dict response elements map to fallback
- **WHEN** the LLM server returns a response whose `choices` element is not an object (e.g. `{"choices": ["oops"]}`) or whose `message` is not an object (e.g. `{"choices": [{"message": "oops"}]}`)
- **THEN** the wrapper raises LLMUnavailable with reason `llm_unavailable` and the node produces its 200 fallback — never an AttributeError, never a 5xx