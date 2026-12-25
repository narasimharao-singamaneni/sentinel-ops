## MODIFIED Requirements

### Requirement: Per-incident ROI time saved
On RCA completion the analyze response and the pushed incident SHALL include an `roi` object (computed at the finalize stage) containing at least: `{"manual_base_minutes": 0.0, "agent_seconds": 0.0, "tool_seconds": 0.0, "approval_wait_seconds": 0.0, "distinct_error_signatures": 0, "distinct_services": 0, "time_saved_minutes": 0.0, "adjustment_factors": {}, "writeback_status": "ok | failed | not_attempted"}`.

`manual_base_minutes` comes from the cited runbook's frontmatter (`manual_triage_base_minutes`, the v1 mechanism kept), summed per cited doc capped at the top citation only (avoiding double-count). If the top cited runbook lacks the field, the base SHALL fall back to 180, MUST NOT raise, and the fallback SHALL be recorded. There MUST NOT be a single hardcoded universal manual baseline; bases come from runbook metadata.

`agent_seconds` is the graph wall time measured from the moment an analyze entry point received the request (`received_at`, stamped server-side at entry by every analyze entry point — the HTTP endpoint and the CLI `analyze` command alike) to finalize — the event's own `timestamp` is never the measurement basis. A backfilled or manually-posted event carrying a stale or future stamp therefore reports honest processing time, not the stamp delta; for live events `received_at` equals the event instant within milliseconds, so live behavior is unchanged. `approval_wait_seconds` is `decided_at − created_at` from the approval row — measurable only on the APPROVAL_REQUIRED path; AUTO executions report 0 (correct, not missing). `distinct_error_signatures` and `distinct_services` SHALL be computed by the correlate node from the actual correlation window (v1 hardcoded both to 1, so its adjustment terms could never fire); the time-saved adjustment formula keeps v1's shape but receives these real values, and its confidence adjustment adds `60 × conf` minutes of credit — confidence-scaled, so conf 0.0 earns zero credit — replacing v1's `60 × (1 − conf)`, which paid a failed RCA for its failure.

The ROI write-back to openwindow (`POST /api/v1/incidents/{id}/roi`) MUST check the response status: one retry on 5xx/transport failure, then a structured log line and `writeback_status: "failed"`. ROI is never a reason to 5xx.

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