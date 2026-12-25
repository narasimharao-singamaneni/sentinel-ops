## MODIFIED Requirements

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

## ADDED Requirements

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