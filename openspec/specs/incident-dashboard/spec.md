# incident-dashboard Specification

## Purpose
The user-facing Control Desk: a clean, fast, offline-friendly dashboard on openwindow where operators review AI-generated incidents — root cause, evidence citations, confidence, recommended dry-run action, and time saved — and approve execution with explicit confirmation, plus the health and data endpoints that machines rely on.

## Requirements

### Requirement: Service health endpoint
openwindow SHALL expose `GET /health/` returning HTTP 200 when the service is ready. This endpoint is the readiness signal used by the live test harness.

#### Scenario: Health reports readiness
- **WHEN** openwindow is running
- **THEN** `GET /health/` returns 200

### Requirement: Ingest response contract
The existing ingest endpoint SHALL remain contract-compatible, and its successful response MUST additively include: `id` (string), `created_at` (string, timestamp), and `duplicate` (boolean). For a newly created incident: `id` is the new incident id, `created_at` is the creation timestamp, `duplicate` is false. For a duplicate-suppressed incident: `id` is the existing incident id, `created_at` is the existing incident's creation timestamp when available, `duplicate` is true — and the response MUST NOT claim a status no incident holds (the duplicate-suppressed response carries the existing incident's identifiers and the `duplicate` flag, never a phantom lifecycle status; suppressed duplicates are recorded in the duplicate-hit ledger instead).

Ingest SHALL validate field lengths against the schema's declared limits before any database write: a `target_resource` longer than the model's declared max_length (255) or a `policy_mode` longer than the model's declared max_length (20) MUST return a 4xx naming the offending field — never a 500 — on every database engine (limits are read from the model's field metadata so view and schema cannot diverge). `policy_mode` SHALL additionally be a JSON string: a non-string `policy_mode` MUST be rejected with a 4xx naming the field — never a 500 — on every engine, because an unconverted non-string value reaching the varchar column raises at the write. Among strings, `policy_mode` validation is length-only — the raw value passthrough contract is preserved, an unknown-but-within-limit mode is data, not an ingest failure.

Ingest SHALL also validate field SHAPES before any database write, on every engine: `confidence` SHALL be a real number — a JSON boolean MUST be rejected (Python's `bool` subclasses `int`, so `true` would otherwise pass the numeric range check and store 1.0); `root_cause` SHALL carry non-whitespace content (a whitespace-only string is dedup-distinct junk, not an incident); a present `citations` SHALL be a JSON array, with JSON null normalized to absent (no citations stored — never a stored `None`); a present `roi` SHALL be a JSON object or null. Numbers inside a present `roi` or `citations` SHALL be finite: a NaN or Infinity float — including one produced by a literal that overflows to infinity (e.g. `1e400`), which plain JSON parsing accepts — MUST be rejected with a 4xx naming the offending field and no row written; the jsonb column cannot store non-finite floats and the write would otherwise raise on every engine. Every shape violation MUST return a 4xx naming the offending field with no row written.

The dedup guard SHALL be atomic: the check-and-create runs serialized within the serving process inside a transaction, so two concurrent identical ingests MUST yield exactly one incident row and one duplicate-hit ledger entry. Every suppressed duplicate SHALL append a row to the duplicate-hit ledger referencing the original incident (see Duplicate-hit ledger).

#### Scenario: New incident response
- **WHEN** a client ingests a novel incident
- **THEN** the 201 response includes the new incident's `id`, its `created_at`, and `duplicate: false`

#### Scenario: Duplicate-suppressed response
- **WHEN** a client ingests an incident matching one created within the dedupe window
- **THEN** the response includes the existing incident's `id`, its `created_at` when available, and `duplicate: true`

#### Scenario: Original required-field validation unchanged
- **WHEN** a client POSTs a payload with only the original required fields (root_cause, confidence, target_resource)
- **THEN** the incident is created exactly as before, with any new optional fields empty

#### Scenario: Over-length fields are rejected with 4xx, never 500
- **WHEN** a client ingests with a `target_resource` longer than 255 characters or a `policy_mode` longer than 20 characters
- **THEN** the response is a 4xx naming the offending field and no row is written — on every database engine, including PostgreSQL where the schema limit would otherwise raise an unhandled truncation error

#### Scenario: Concurrent identical ingests yield exactly one incident
- **WHEN** two clients ingest the same incident (identical root_cause and target_resource) concurrently
- **THEN** the database contains exactly one incident row for that evidence and the duplicate-hit ledger records one absorbed hit

#### Scenario: A boolean confidence is rejected, not stored as 1.0
- **WHEN** a client ingests with `"confidence": true`
- **THEN** the response is a 4xx naming `confidence` and no row is written — the bool-is-int trap never stores a fabricated 1.0

#### Scenario: Whitespace-only root cause is rejected
- **WHEN** a client ingests with a `root_cause` of only whitespace
- **THEN** the response is a 4xx naming `root_cause` — dedup-distinct junk never becomes an incident

#### Scenario: Malformed citations and roi are rejected, null citations normalize
- **WHEN** a client ingests with `"citations": null`, or with a `citations` that is not an array, or an `roi` that is neither an object nor null
- **THEN** null citations normalize to absent (the incident is created with no citations), while non-array citations and non-object non-null roi are rejected with a 4xx naming the field

#### Scenario: Non-string policy_mode is rejected with 4xx, never 500
- **WHEN** a client ingests with a `policy_mode` that is not a JSON string (a number, list, or object)
- **THEN** the response is a 4xx naming `policy_mode` and no row is written — on every database engine, including PostgreSQL where the unconverted value would otherwise raise at the varchar column

#### Scenario: Non-finite floats in roi or citations are rejected
- **WHEN** a client ingests with a `roi` or `citations` carrying a NaN or Infinity float — as a literal or as a value that overflows to infinity (e.g. `1e400`)
- **THEN** the response is a 4xx naming the offending field and no row is written — the non-finite value never reaches the jsonb write

### Requirement: Incident display
The dashboard SHALL display every incident with: status (as a color-coded badge), root cause text, confidence as a percentage, target resource, evidence citations in the v2 shape — each citation rendered as its `kind`, its `ref`, and for chunk citations the `quote` with the validator-set `verified` badge (v1's trace/span/snippet field names MUST NOT appear in rendered output) — the recommended dry-run payload (an empty object because the action was routed to manual review renders as "no remediation payload — manual review", never a bare `{}`), and timestamps.

#### Scenario: Live incident renders fully
- **WHEN** an incident exists in the database
- **THEN** the dashboard page shows its status badge, root cause, confidence, target resource, citations with kind/ref/quote/verified, and dry-run payload

#### Scenario: Manual-review outcome shows no bare payload
- **WHEN** an incident's dry-run payload is empty because its action was routed to manual review
- **THEN** the row states manual review with no remediation payload instead of rendering `{}`

#### Scenario: V1 field names are never rendered
- **WHEN** the data endpoint serves a row with v2 citation fields
- **THEN** the rendered row contains no trace/span placeholders and none of the v1-only field names (`source`, `snippet`, `runbook_class`, `tool_time_minutes`)

### Requirement: Summary counts
The dashboard header SHALL show aggregate counts: total, new, executed, and duplicate hits — the last counted from the duplicate-hit ledger (absorption events), because suppressed duplicates create no incident rows — plus a cumulative estimated time saved that sums `time_saved_minutes` from incidents whose ROI outcome is `executed` or absent (legacy rows only): incidents with a non-executed outcome (`expired`, `rejected`, `manual_review`, `not_executed`) contribute 0. No chip SHALL represent a status no writer produces: the approved chip is removed (nothing writes APPROVED — decisions live on Sentinel's approval row and the operation record, and the incident table is read-only). The cumulative time-saved chip MUST be sign-aware: a negative cumulative value renders with warning semantics, never success color.

#### Scenario: Counts reflect current state
- **WHEN** two incidents exist (one new, one executed)
- **THEN** the header shows total 2, new 1, executed 1, and the cumulative time saved equals the sum of the incidents' non-null roi values

#### Scenario: Negative cumulative renders as warning
- **WHEN** the summed time saved across incidents is negative
- **THEN** the chip renders the negative value with warning semantics

#### Scenario: Duplicates counts the ledger, not incidents
- **WHEN** two duplicates of one incident are suppressed within the dedupe window
- **THEN** the duplicates chip shows 2 (the ledger's row count) while the incident table still holds exactly one incident for that evidence

#### Scenario: Non-executed incidents do not inflate cumulative savings
- **WHEN** the dashboard includes incidents with `expired`, `rejected`, and `executed` ROI outcomes
- **THEN** only the executed incidents' `time_saved_minutes` contribute to the cumulative chip, legacy roi rows without an outcome keep counting, and the non-executed ones contribute 0

### Requirement: Time-saved visualization
Each incident with a roi object SHALL display its estimated time saved with an auditable breakdown built from the v2 ROI fields: the runbook manual base (`manual_base_minutes`, attributed to the runbook knowledge base), measured agent time (`agent_seconds`), measured tool time (`tool_seconds`), approval wait (`approval_wait_seconds`), the applied adjustment factors (`adjustment_factors`, including the confidence-scaled credit), and the resulting `time_saved_minutes`. The display MUST be labeled "knowledge-base baseline vs measured tool time" and MUST NOT present the estimate as a universal hardcoded fact. Time-saved values MUST be sign-aware: a negative value renders with warning semantics (warning color and warning glyph), never with success color.
Outcome-aware rendering: an incident whose `roi.outcome` is not `executed` (`rejected`, `expired`, `manual_review`, `not_executed`) SHALL render an outcome line explaining why no savings were realized (e.g. "approval expired — no decision within the TTL window; remediation never ran"), SHALL suppress the time-saved headline, and SHALL keep the measured agent time visible — that work was real. An incident with no roi whose policy decision is `APPROVAL_REQUIRED` and which has not executed SHALL render a pending-approval message ("pending approval — time saved is computed after the remediation runs") instead of an "unavailable" mark. An roi object lacking an `outcome` field (legacy rows) SHALL be treated as executed. "Unavailable" SHALL remain only for roi-less incidents that are not awaiting approval (legacy rows, in-flight processing).

#### Scenario: Breakdown is visible per incident
- **WHEN** an incident with a roi object is displayed
- **THEN** the page shows the manual base, agent time, tool time, approval wait, adjustment factors, and time saved, with the baseline explicitly attributed to the runbook knowledge base

#### Scenario: Null ROI rendered without error
- **WHEN** an incident has no roi object and is not awaiting approval
- **THEN** the page renders the incident normally and marks time saved as unavailable (no error, no fake value)

#### Scenario: Negative time saved reads as a warning
- **WHEN** an incident's time saved is negative
- **THEN** the value renders with warning semantics, not success color

#### Scenario: Pending approval shows a pending message
- **WHEN** an incident has no roi, its policy decision is `APPROVAL_REQUIRED`, and it has not executed
- **THEN** the row shows a pending-approval message stating time saved is computed after the remediation runs — never a bare "unavailable"

#### Scenario: Expired outcome shows the outcome line with no savings
- **WHEN** an incident's roi carries `outcome: "expired"`
- **THEN** the row states the approval expired and remediation never ran, the time-saved headline is suppressed, and the measured agent time remains visible

#### Scenario: Rejected and manual-review outcomes render their own outcome lines
- **WHEN** an incident's roi carries `outcome: "rejected"` or `outcome: "manual_review"`
- **THEN** the row shows the corresponding outcome line with the time-saved headline suppressed

#### Scenario: Legacy roi without outcome renders as executed
- **WHEN** an incident's roi object has no `outcome` field
- **THEN** the card renders the time-saved headline and breakdown as before, unchanged

### Requirement: Dashboard data endpoint
The endpoint `GET /dashboard/data/` SHALL return JSON with counts and incident rows, and MUST handle incidents with `roi = null` gracefully: missing ROI MUST contribute 0 to the cumulative time saved and MUST NOT cause a 500; the endpoint MUST still return counts and incident rows. The polled incident rows SHALL be the light field set — the fields the dashboard renders in its rows and evidence summary (identifiers, status, policy decision, root cause, confidence, target resource, citations, dry-run payload, roi, timestamps) — and MUST NOT carry the heavyweight raw log: the raw log is served on demand through the per-incident raw-log endpoint below, fetched when the operator opens a row's evidence details, so evidence stays reachable without re-delivering it on every poll. The initial server-side render of the dashboard is unaffected (it carries the raw log inline, one time).

The endpoint `GET /dashboard/incidents/<pk>/raw-log/` SHALL return the raw log of the referenced incident as JSON (read-only; an unknown incident id is a 404, non-GET methods are rejected). It is the sole wire path for the raw log after ingest; the dashboard caches the fetched raw log per incident for the session.

#### Scenario: Null ROI does not break the data endpoint
- **WHEN** the database contains incidents with `roi = null` and the endpoint is called
- **THEN** the response is 200 JSON with correct counts, incident rows present, and cumulative time saved counting only the non-null roi values

#### Scenario: Polled rows carry no raw log
- **WHEN** the data endpoint is polled and incidents exist with raw logs
- **THEN** every incident row in the response carries the light field set and no `raw_log` key

#### Scenario: Raw log is served on demand
- **WHEN** the dashboard fetches the raw-log endpoint for an incident id
- **THEN** the response is 200 JSON carrying that incident's raw log, and an unknown incident id yields 404

### Requirement: Raw-log retention
Openwindow SHALL provide an opt-in retention path for the heavyweight raw log: a management command that sets the raw log to null on incidents older than a configured number of days, leaving the incidents themselves — and every other evidence field (citations, dry-run payload, policy fields, roi) — untouched. Retention SHALL be off by default: with no configured retention window and no explicit flag, the command is inert and reports so. Pruning SHALL require explicit operator intent (command flag or configuration knob) and SHALL report what it pruned; no automatic sweep runs without an operator wiring one around the command.

#### Scenario: Pruning expires raw logs, not incidents
- **WHEN** the retention command runs with a window and older incidents carry raw logs
- **THEN** those incidents' raw logs are null while the incidents, their citations, dry-run payloads, and roi values remain

#### Scenario: Retention is inert until configured
- **WHEN** the retention command runs with no configured window and no flag
- **THEN** nothing is pruned and the command reports that retention is not configured

### Requirement: Approve with confirmation
The approve action SHALL require an explicit user confirmation (with an optional note) before submitting. Decisions are made on the approval queue — its items carry the `thread_id` and are the sole decision surface (the incident-keyed v1 approve view is retired: nothing links an incident id to a thread). The dashboard SHALL post the v2 execute contract to Sentinel — `POST /api/v1/execute` with `{thread_id, approved, approved_by, note}` — server-side via httpx (the 5s timeout is kept). The response `status` SHALL map to what the dashboard shows, and NO mapping outcome writes incident status directly: `EXECUTED` → success state, and the incident shows EXECUTED after refresh (the graph's `execute_remediation` node wrote it through openwindow's guarded status route — the single writer); `REJECTED` → a warning "rejected by {approved_by}" with NO status change (`Incident.Status` has no REJECTED — the decision is recorded on Sentinel's approval row + the operation record, and the incident stays NEW); `EXPIRED` / `ALREADY_DECIDED` / `NOT_FOUND` → a dashboard warning with NO status change; `UNKNOWN` / `IN_PROGRESS` → a dashboard warning ("reconciling / already running") with NO status change — the operation record, not the incident, tracks the outcome until reconciliation; a transport failure → a warning "Sentinel unreachable — decision NOT recorded" (no claim happened, so a retry is safe).

#### Scenario: Confirmation then execution
- **WHEN** the operator clicks approve on a pending approval queue item and confirms
- **THEN** the approve request is sent with the thread_id, and after refresh the incident shows EXECUTED (when Sentinel acknowledged execution)

#### Scenario: Cancelled confirmation submits nothing
- **WHEN** the operator clicks approve but cancels the confirmation
- **THEN** no approve request is sent, the approval stays PENDING, and the incident remains NEW

#### Scenario: Rejection is a warning, not a status
- **WHEN** Sentinel answers `REJECTED`
- **THEN** the dashboard shows "rejected by {approved_by}" as a warning and the incident status is unchanged — the decision lives on Sentinel's approval row and the operation record, never on the incident

#### Scenario: Expired or already-decided warns without changing status
- **WHEN** Sentinel answers `EXPIRED`, `ALREADY_DECIDED`, or `NOT_FOUND`
- **THEN** the dashboard shows a warning and the incident status is unchanged

#### Scenario: Reconciling outcome is visible
- **WHEN** Sentinel answers `UNKNOWN` or `IN_PROGRESS`
- **THEN** the dashboard shows a reconciling / already-running warning and the incident is NOT marked EXECUTED

### Requirement: Auto-refresh
The dashboard SHALL refresh incident data without a full page reload by polling `GET /dashboard/data/` at approximately 10-second intervals, and SHALL refresh the approval queue by polling the server-side proxy `GET /dashboard/approvals/` on the same interval. The reconciliation queue, decision-history, and execution-history sections SHALL refresh through their own server-side proxy views on the same interval — one page, one poll cadence, no extra reload mechanism.

#### Scenario: New incident appears without reload
- **WHEN** a new incident is ingested while the dashboard is open
- **THEN** it appears on the dashboard within one polling interval without the user reloading the page

#### Scenario: Pending approval appears without reload
- **WHEN** a Sentinel incident lands in APPROVAL_REQUIRED while the dashboard is open
- **THEN** it appears in the approval queue within one polling interval

#### Scenario: History sections refresh without reload
- **WHEN** an approval settles or an operation's state changes while the dashboard is open
- **THEN** the decision-history and execution-history sections reflect it within one polling interval, without a page reload

### Requirement: Offline-friendly assets
The dashboard SHALL use no external assets (no CDN, no external fonts, no external scripts) — all CSS and JavaScript MUST be served locally.

#### Scenario: Renders without internet
- **WHEN** the dashboard is loaded in an offline browser environment
- **THEN** all styles and interactive behavior work normally

### Requirement: Approval queue
The dashboard SHALL render pending approvals as a queue. Each item SHALL show: action, risk class, confidence (a number beside its bar — the bar is decoration, the number is the fact), RCA summary, citations, the runbook's `risk_class` hint (surfaced as text to the approver, never as a routing input), and expiry as an absolute time string. Approve, Reject, and Acknowledge buttons act per item. Acknowledge (manual-handling — the operator fixed the incident outside Sentinel or judged it not worth executing) SHALL post `{sentinel}/api/v1/approvals/{thread_id}/acknowledge` with `{acknowledged_by, note}` server-side through a proxy view: Sentinel's approval row moves to `ACKNOWLEDGED`, the incident is left untouched (the same posture as reject — `Incident.Status` has no REJECTED, and acknowledge adds no status of its own), and no execution ever occurs for that thread. The queue SHALL be fed by a new server-side Django proxy view (`GET /dashboard/approvals/`) that fetches `GET {sentinel}/api/v1/approvals?status=PENDING` server-side via httpx and returns the JSON to the page's existing poll — the whole dashboard stays same-origin; Sentinel's CORS is NOT widened for the browser. The accessibility floor SHALL hold: Approve/Reject/Acknowledge are real `<button>`s in tab order with visible focus; approve opens a confirm step whose note field is a labeled `<textarea>`; the queue container carries `aria-live="polite"` (one coherent announcement per change, no focus stealing); risk class is never color-only (text badge); expiry is text, not an animation (any countdown is enhancement whose absence conveys nothing); and a failed poll shows a plain-text "approvals unavailable — retry" line — an empty queue and a broken poll must never look the same.

#### Scenario: Queue renders pending approvals with the risk hint
- **WHEN** a pending approval exists whose runbook declares risk hint "high"
- **THEN** the queue shows the action, risk class as a text badge, confidence as a number, the runbook hint as text, and the absolute expiry time

#### Scenario: Poll failure is visible, not silent
- **WHEN** the proxy poll errors
- **THEN** the queue shows "approvals unavailable — retry" instead of an empty list

#### Scenario: Keyboard-only approval
- **WHEN** the operator approves using only the keyboard
- **THEN** focus reaches the Approve button, the confirm step opens with a labeled note field, and the decision submits — no drag, hover-only, or pointer-gesture interaction anywhere in the decision path

#### Scenario: Acknowledge records manual handling without executing
- **WHEN** the operator clicks Acknowledge on a pending item and Sentinel answers `ACKNOWLEDGED`
- **THEN** the item leaves the pending queue, the decision appears in the decision history as ACKNOWLEDGED with the operator and timestamp, the incident status is unchanged, and no execution occurred

### Requirement: Reconciliation queue
The dashboard SHALL render a reconciliation section listing operations in `UNKNOWN` status, fed through a server-side Django proxy view (`GET /dashboard/operations/`) that fetches `GET {sentinel}/api/v1/operations?status=UNKNOWN` server-side via httpx and is polled on the dashboard's refresh interval — the same-origin rule as the approval queue; Sentinel's CORS is NOT widened. Each item SHALL show action, target, attempt count, and age, with Reconcile and Retry buttons: Reconcile POSTs `{sentinel}/api/v1/operations/{id}/reconcile` and Retry POSTs `{sentinel}/api/v1/operations/{id}/retry`, both server-side through proxy views, and the queue refreshes from the response. The Retry button SHALL be enabled only when Sentinel's record says the operation is retry-eligible (`FAILED`, or `UNKNOWN` with a stored `not_applied` verdict) — the button state mirrors Sentinel's guard, and a stale click gets Sentinel's `409` rendered as a plain-text warning. The approval queue's accessibility floor applies (real buttons in tab order with visible focus; a failed poll shows a plain-text line — an empty queue and a broken poll must never look the same). There is NO timer and no automatic reconcile or retry — these buttons and the CLI equivalents are the only triggers.

#### Scenario: UNKNOWN operation is reconciled from the dashboard
- **WHEN** an operation lands in UNKNOWN after a tool timeout and the operator clicks Reconcile
- **THEN** the dashboard shows the verdict (applied / not_applied / unknown) and the updated operation status, and the queue refreshes

#### Scenario: Stale retry click is rejected visibly
- **WHEN** the operator clicks Retry on an operation that is not retry-eligible (e.g. UNKNOWN without a `not_applied` verdict)
- **THEN** Sentinel's 409 is rendered as a plain-text warning and the operation record is unchanged

### Requirement: Decision history
The dashboard SHALL render a collapsed decision-history section listing settled approvals in `REJECTED`, `EXPIRED`, or `ACKNOWLEDGED` status, fed through a server-side Django proxy view (`GET /dashboard/decisions/`) that fetches `GET {sentinel}/api/v1/approvals?status=REJECTED,EXPIRED,ACKNOWLEDGED` server-side via httpx and is polled on the dashboard's refresh interval — the same-origin rule as the approval queue; Sentinel's CORS is NOT widened. Each row SHALL show: action, target, the settled status as text, who decided and when, and the note when present, newest first. The section SHALL be read-only — no buttons; APPROVED and AUTO_APPROVED rows SHALL NOT appear here (their outcome is the operation's, rendered by the execution history). The approval queue's accessibility floor applies to a failed poll: a plain-text "decision history unavailable — retry" line — an empty section and a broken poll must never look the same.

#### Scenario: Settled decision appears in history
- **WHEN** a pending approval is rejected, expires, or is acknowledged while the dashboard is open
- **THEN** the item leaves the pending queue and a row appears in the decision history within one polling interval, with the settled status, decider, and timestamp as text

#### Scenario: History poll failure is visible, not silent
- **WHEN** the decisions proxy poll errors
- **THEN** the section shows "decision history unavailable — retry" instead of an empty list

### Requirement: Execution history
The dashboard SHALL render a collapsed, read-only execution-history section listing every operation — AUTO and approved alike — fed through a server-side Django proxy view (`GET /dashboard/operations/history/`) that fetches `GET {sentinel}/api/v1/operations` (no status filter) server-side via httpx and is polled on the dashboard's refresh interval — the same-origin rule as the approval queue; Sentinel's CORS is NOT widened. Each row SHALL show: action, target, mode (auto / approval), the operation status as text, attempt count, and age, newest first; an `UNKNOWN` row points at the reconciliation queue as the place where the operation can be acted on. The section SHALL be read-only — the mutating controls on the page remain the approval queue's approve/reject/acknowledge and the reconciliation queue's reconcile/retry, and nothing else. A failed poll shows a plain-text "execution history unavailable — retry" line — an empty section and a broken poll must never look the same.

#### Scenario: AUTO-mode execution is visible without any click
- **WHEN** a high-confidence incident executes in AUTO mode while the dashboard is open
- **THEN** its operation appears in the execution history within one polling interval with mode "auto" and status SUCCEEDED — no dashboard interaction was involved

#### Scenario: Execution history poll failure is visible, not silent
- **WHEN** the operations-history proxy poll errors
- **THEN** the section shows "execution history unavailable — retry" instead of an empty list

### Requirement: Manual-review flagging
The ingest endpoint SHALL accept and store `policy_mode` (`AUTO` | `APPROVAL_REQUIRED` | `MANUAL_REVIEW`) and `policy_reason` (free text) as optional additive fields on incident creation — absent fields store null and the incident is created exactly as before. The dashboard SHALL render incidents whose stored `policy_mode` is `MANUAL_REVIEW` with a manual-review badge and the policy reason as text, so an operator can distinguish an incident awaiting approval from one that needs a human. Incidents with no stored policy_mode render without the badge. The accessibility floor applies: the badge is text, never color-only.

#### Scenario: Manual-review incident is flagged
- **WHEN** an incident is ingested with policy_mode MANUAL_REVIEW and a reason
- **THEN** the dashboard row shows the manual-review badge and the reason as text

#### Scenario: Legacy incidents render without badge
- **WHEN** an incident was ingested before policy fields existed (stored null)
- **THEN** the row renders normally with no manual-review badge and no error

### Requirement: Dark Control Desk theme
The dashboard SHALL render as a dark control desk: a dark surface palette defined via CSS custom properties; a top bar with a Sentinel connection status pill (connected / unreachable, naming the target), system health, and the refresh cadence; KPI cards for total, new/unresolved, executed, duplicates (counted from the duplicate-hit ledger), and total time saved — no card for a status no writer produces — each carrying a sparkline of recent polled values, empty until at least two samples exist, never fabricated history, and warning semantics for a negative total; the incident/approval table SHALL be filterable through tabs (All, Pending Approval, Auto-Triage, History) partitioned by policy mode and lifecycle, plus a search box over root cause and target, with status badges and confidence pills — the incident table is strictly READ-ONLY: no row carries an Approve, Reject, Acknowledge, or any other mutating control, because the approval queue remains the sole decision surface (frozen v2 contract) and the reconciliation queue keeps its reconcile/retry controls; and the Reconciliation, Decision history, and Execution history sections SHALL render as collapsible drawers carrying count badges. The theme MUST preserve the existing accessibility floor (real buttons in tab order with visible focus, aria-live queues, text-not-color-only status), the offline-friendly assets rule (no external CSS, fonts, or scripts), and the plain-text poll-failure lines — an empty queue and a broken poll must never look the same.

#### Scenario: Theme renders all regions
- **WHEN** the dashboard loads
- **THEN** the top bar, KPI cards, filterable table, and collapsible drawers all render in the dark palette with zero external asset requests

#### Scenario: Filter tabs partition the table
- **WHEN** the operator selects a filter tab or types in the search box
- **THEN** the incident table shows only matching rows without a page reload

#### Scenario: Drawers collapse and expand
- **WHEN** the operator toggles a history drawer
- **THEN** its contents collapse or expand and the toggle exposes the expanded state to assistive technology

#### Scenario: Keyboard approval still works under the theme
- **WHEN** the operator approves using only the keyboard
- **THEN** focus reaches the controls, the confirm step opens with a labeled note field, and the decision submits

### Requirement: Duplicate-hit ledger
The ingest endpoint SHALL record every suppressed duplicate as an append-only row in the duplicate-hit ledger, referencing the original incident — one row per absorption event; the ledger never deduplicates itself. The ledger is the sole record of suppressed duplicates: no marker incident rows are created for them (a marker row would hijack the dedup lookup — the guard's own SELECT would match it — and break the exactly-one-incident guarantee), and the dashboard's duplicates count SHALL be the ledger's row count, so absorption is visible and countable instead of a silent disappearance. Ledger rows share the referenced incident's lifecycle: if the referenced incident is ever removed, its ledger entries are removed with it.

#### Scenario: Suppression is recorded, not materialized
- **WHEN** a duplicate is suppressed at ingest
- **THEN** exactly one ledger row is appended referencing the original incident, and the incident table gains no row

#### Scenario: Ledger count drives the duplicates KPI
- **WHEN** the ledger holds N rows
- **THEN** the dashboard's duplicates count shows N, regardless of how many incidents those rows' originals number
