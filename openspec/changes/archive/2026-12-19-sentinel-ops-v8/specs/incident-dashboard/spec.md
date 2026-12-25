## MODIFIED Requirements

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

## ADDED Requirements

### Requirement: Raw-log retention
Openwindow SHALL provide an opt-in retention path for the heavyweight raw log: a management command that sets the raw log to null on incidents older than a configured number of days, leaving the incidents themselves — and every other evidence field (citations, dry-run payload, policy fields, roi) — untouched. Retention SHALL be off by default: with no configured retention window and no explicit flag, the command is inert and reports so. Pruning SHALL require explicit operator intent (command flag or configuration knob) and SHALL report what it pruned; no automatic sweep runs without an operator wiring one around the command.

#### Scenario: Pruning expires raw logs, not incidents
- **WHEN** the retention command runs with a window and older incidents carry raw logs
- **THEN** those incidents' raw logs are null while the incidents, their citations, dry-run payloads, and roi values remain

#### Scenario: Retention is inert until configured
- **WHEN** the retention command runs with no configured window and no flag
- **THEN** nothing is pruned and the command reports that retention is not configured