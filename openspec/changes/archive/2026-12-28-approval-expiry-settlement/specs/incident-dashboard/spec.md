# Spec Delta

## MODIFIED Requirements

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