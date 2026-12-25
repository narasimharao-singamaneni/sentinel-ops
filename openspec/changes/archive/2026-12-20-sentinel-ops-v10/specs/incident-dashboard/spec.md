# incident-dashboard Spec Delta

## MODIFIED Requirements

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