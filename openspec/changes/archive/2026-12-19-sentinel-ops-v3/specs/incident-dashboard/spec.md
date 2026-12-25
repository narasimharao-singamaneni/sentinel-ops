## MODIFIED Requirements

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

### Requirement: Time-saved visualization
Each incident with a roi object SHALL display its estimated time saved with an auditable breakdown built from the v2 ROI fields: the runbook manual base (`manual_base_minutes`, attributed to the runbook knowledge base), measured agent time (`agent_seconds`), measured tool time (`tool_seconds`), approval wait (`approval_wait_seconds`), the applied adjustment factors (`adjustment_factors`, including the confidence-scaled credit), and the resulting `time_saved_minutes`. The display MUST be labeled "knowledge-base baseline vs measured tool time" and MUST NOT present the estimate as a universal hardcoded fact. Time-saved values MUST be sign-aware: a negative value renders with warning semantics (warning color and warning glyph), never with success color.

#### Scenario: Breakdown is visible per incident
- **WHEN** an incident with a roi object is displayed
- **THEN** the page shows the manual base, agent time, tool time, approval wait, adjustment factors, and time saved, with the baseline explicitly attributed to the runbook knowledge base

#### Scenario: Null ROI rendered without error
- **WHEN** an incident has no roi object
- **THEN** the page renders the incident normally and marks time saved as unavailable (no error, no fake value)

#### Scenario: Negative time saved reads as a warning
- **WHEN** an incident's time saved is negative
- **THEN** the value renders with warning semantics, not success color

### Requirement: Summary counts
The dashboard header SHALL show aggregate counts: total, new, approved, executed, and duplicate-ignored incidents, plus a cumulative estimated time saved across all incidents. The cumulative time-saved chip MUST be sign-aware: a negative cumulative value renders with warning semantics, never success color.

#### Scenario: Counts reflect current state
- **WHEN** two incidents exist (one new, one executed)
- **THEN** the header shows total 2, new 1, executed 1, and the cumulative time saved equals the sum of the incidents' non-null roi values

#### Scenario: Negative cumulative renders as warning
- **WHEN** the summed time saved across incidents is negative
- **THEN** the chip renders the negative value with warning semantics

## ADDED Requirements

### Requirement: Manual-review flagging
The ingest endpoint SHALL accept and store `policy_mode` (`AUTO` | `APPROVAL_REQUIRED` | `MANUAL_REVIEW`) and `policy_reason` (free text) as optional additive fields on incident creation — absent fields store null and the incident is created exactly as before. The dashboard SHALL render incidents whose stored `policy_mode` is `MANUAL_REVIEW` with a manual-review badge and the policy reason as text, so an operator can distinguish an incident awaiting approval from one that needs a human. Incidents with no stored policy_mode render without the badge. The accessibility floor applies: the badge is text, never color-only.

#### Scenario: Manual-review incident is flagged
- **WHEN** an incident is ingested with policy_mode MANUAL_REVIEW and a reason
- **THEN** the dashboard row shows the manual-review badge and the reason as text

#### Scenario: Legacy incidents render without badge
- **WHEN** an incident was ingested before policy fields existed (stored null)
- **THEN** the row renders normally with no manual-review badge and no error

### Requirement: Dark Control Desk theme
The dashboard SHALL render as a dark control desk: a dark surface palette defined via CSS custom properties; a top bar with a Sentinel connection status pill (connected / unreachable, naming the target), system health, and the refresh cadence; KPI cards for total, new/unresolved, approved, executed, duplicates, and total time saved, each carrying a sparkline of recent polled values — empty until at least two samples exist, never fabricated history — and warning semantics for a negative total; the incident/approval table SHALL be filterable through tabs (All, Pending Approval, Auto-Triage, History) partitioned by policy mode and lifecycle, plus a search box over root cause and target, with status badges and confidence pills — the incident table is strictly READ-ONLY: no row carries an Approve, Reject, Acknowledge, or any other mutating control, because the approval queue remains the sole decision surface (frozen v2 contract) and the reconciliation queue keeps its reconcile/retry controls; and the Reconciliation, Decision history, and Execution history sections SHALL render as collapsible drawers carrying count badges. The theme MUST preserve the existing accessibility floor (real buttons in tab order with visible focus, aria-live queues, text-not-color-only status), the offline-friendly assets rule (no external CSS, fonts, or scripts), and the plain-text poll-failure lines — an empty queue and a broken poll must never look the same.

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