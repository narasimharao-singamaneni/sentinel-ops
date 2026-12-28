# Spec Delta

## MODIFIED Requirements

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