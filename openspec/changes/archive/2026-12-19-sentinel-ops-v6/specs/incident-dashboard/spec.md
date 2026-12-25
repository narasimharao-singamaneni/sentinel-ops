## MODIFIED Requirements

### Requirement: Ingest response contract
The existing ingest endpoint SHALL remain contract-compatible, and its successful response MUST additively include: `id` (string), `created_at` (string, timestamp), and `duplicate` (boolean). For a newly created incident: `id` is the new incident id, `created_at` is the creation timestamp, `duplicate` is false. For a duplicate-suppressed incident: `id` is the existing incident id, `created_at` is the existing incident's creation timestamp when available, `duplicate` is true — and the response MUST NOT claim a status no incident holds (the duplicate-suppressed response carries the existing incident's identifiers and the `duplicate` flag, never a phantom lifecycle status; suppressed duplicates are recorded in the duplicate-hit ledger instead).

Ingest SHALL validate field lengths against the schema's declared limits before any database write: a `target_resource` longer than the model's declared max_length (255) or a `policy_mode` longer than the model's declared max_length (20) MUST return a 4xx naming the offending field — never a 500 — on every database engine (limits are read from the model's field metadata so view and schema cannot diverge; `policy_mode` validation is length-only — the raw value passthrough contract is preserved, an unknown-but-within-limit mode is data, not an ingest failure).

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

### Requirement: Summary counts
The dashboard header SHALL show aggregate counts: total, new, executed, and duplicate hits — the last counted from the duplicate-hit ledger (absorption events), because suppressed duplicates create no incident rows — plus a cumulative estimated time saved across all incidents. No chip SHALL represent a status no writer produces: the approved chip is removed (nothing writes APPROVED — decisions live on Sentinel's approval row and the operation record, and the incident table is read-only). The cumulative time-saved chip MUST be sign-aware: a negative cumulative value renders with warning semantics, never success color.

#### Scenario: Counts reflect current state
- **WHEN** two incidents exist (one new, one executed)
- **THEN** the header shows total 2, new 1, executed 1, and the cumulative time saved equals the sum of the incidents' non-null roi values

#### Scenario: Negative cumulative renders as warning
- **WHEN** the summed time saved across incidents is negative
- **THEN** the chip renders the negative value with warning semantics

#### Scenario: Duplicates counts the ledger, not incidents
- **WHEN** two duplicates of one incident are suppressed within the dedupe window
- **THEN** the duplicates chip shows 2 (the ledger's row count) while the incident table still holds exactly one incident for that evidence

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

## ADDED Requirements

### Requirement: Duplicate-hit ledger
The ingest endpoint SHALL record every suppressed duplicate as an append-only row in the duplicate-hit ledger, referencing the original incident — one row per absorption event; the ledger never deduplicates itself. The ledger is the sole record of suppressed duplicates: no marker incident rows are created for them (a marker row would hijack the dedup lookup — the guard's own SELECT would match it — and break the exactly-one-incident guarantee), and the dashboard's duplicates count SHALL be the ledger's row count, so absorption is visible and countable instead of a silent disappearance. Ledger rows share the referenced incident's lifecycle: if the referenced incident is ever removed, its ledger entries are removed with it.

#### Scenario: Suppression is recorded, not materialized
- **WHEN** a duplicate is suppressed at ingest
- **THEN** exactly one ledger row is appended referencing the original incident, and the incident table gains no row

#### Scenario: Ledger count drives the duplicates KPI
- **WHEN** the ledger holds N rows
- **THEN** the dashboard's duplicates count shows N, regardless of how many incidents those rows' originals number