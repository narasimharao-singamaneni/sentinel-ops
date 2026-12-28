# Spec Delta

## MODIFIED Requirements

### Requirement: Structured LLM wrapper
Every LLM call SHALL go through a single wrapper mediating the protocol: an unconstrained chat completion against the local endpoint — no `response_format`; the protocol-level structured-output guarantee is WITHDRAWN because the serving engine's constrained-decoding path degenerates on real-size prompts — with the target schema delivered IN BAND as part of the conversation, since withdrawing the protocol constraint removes the only channel through which the model otherwise learns the expected shape — extraction of the first complete, valid JSON object from the assistant content (markdown fences stripped; the scan SHALL take the first complete object, never a greedy span across multiple blocks), Pydantic validation of the extracted text as the sole structural guarantee, and exactly one repair retry. Placeholder RCA content — `root_cause` or `reasoning` that is empty/whitespace-only or the literal `"..."` — SHALL fail validation and trigger the repair retry. Both fields SHALL also carry the same shape cap (`max_length=2000`), so schema-valid-but-runaway output (e.g. a repetition loop) fails validation and triggers the repair retry — the cap is a shape boundary, never a content judgment. Any failure at any layer SHALL raise the wrapper's single exception (`LLMUnavailable`, reason `llm_unavailable` | `timeout` | `validation_failed`), which every node maps to its documented fail-closed fallback. The wrapper SHALL be the only code that touches the LLM HTTP response, making never-5xx structural: malformed choices, unparseable content, and schema-invalid output are caught at the wrapper boundary, never as unhandled exceptions in nodes. The wrapper SHALL validate response element types before field access: a `choices` element that is not an object, or a `message` that is not an object, SHALL raise `LLMUnavailable` (reason `llm_unavailable`) — no transport-shaped response may raise any other exception class (e.g. `AttributeError`) toward callers. Decoding SHALL use `temperature=0` (greedy) so RCA text is byte-stable for openwindow's dedupe window.

#### Scenario: Every exception class produces a 200 fallback
- **WHEN** the LLM is configured to raise each exception class the wrapper catches (including the empty-choices case that broke v1)
- **THEN** each produces an HTTP 200 fallback response with the matching `fallback_reason`, never a 5xx

#### Scenario: One repair retry, then fallback
- **WHEN** the first LLM response fails schema validation
- **THEN** exactly one repair retry is attempted, and a second failure raises LLMUnavailable with reason `validation_failed`

#### Scenario: Non-dict response elements map to fallback
- **WHEN** the LLM server returns a response whose `choices` element is not an object (e.g. `{"choices": ["oops"]}`) or whose `message` is not an object (e.g. `{"choices": [{"message": "oops"}]}`)
- **THEN** the wrapper raises LLMUnavailable with reason `llm_unavailable` and the node produces its 200 fallback — never an AttributeError, never a 5xx

#### Scenario: The request carries the schema in band
- **WHEN** any structured completion is requested
- **THEN** the request conversation includes the target JSON schema ahead of the caller's messages, and the schema rides through the repair retry unchanged — the first attempt is never structurally dependent on the repair turn to learn the shape

#### Scenario: Fenced, bare, and prose-wrapped JSON all parse
- **WHEN** the LLM returns a valid JSON object wrapped in a ```json code fence, returned bare, or embedded in leading prose
- **THEN** the wrapper extracts the JSON object, validates it against the schema, and returns the model output unchanged in meaning — fence and prose are presentation, not contract

#### Scenario: First complete JSON object wins
- **WHEN** the assistant content contains multiple JSON objects (or a `{` inside prose before the real object)
- **THEN** the wrapper uses the first COMPLETE, valid JSON object — never a greedy span joining two blocks, and never a fragment

#### Scenario: Placeholder RCA content triggers the repair retry
- **WHEN** the first LLM response carries a `root_cause` or `reasoning` that is empty, whitespace-only, or the literal `"..."`
- **THEN** validation fails, the repair retry fires, and a second degenerate response raises LLMUnavailable with reason `validation_failed` — placeholder output can never ride through as a valid RCA

#### Scenario: Schema-valid repetition loops trigger the repair retry
- **WHEN** the first LLM response carries a `root_cause` or `reasoning` that passes the placeholder check but exceeds the 2000-character shape cap (e.g. a repetition loop)
- **THEN** validation fails, the repair retry fires, and a second runaway response raises LLMUnavailable with reason `validation_failed` — degenerate text never reaches the dashboard or the approval queue

#### Scenario: Truncated JSON triggers the repair retry
- **WHEN** the assistant content is cut off mid-object (no complete JSON object exists)
- **THEN** extraction fails, the repair retry fires, and a second truncated response raises LLMUnavailable with reason `validation_failed`

## ADDED Requirements

### Requirement: Live LLM output probe
A standalone, mock-free probe SHALL exercise the production LLM path against the configured endpoint: a structured RCA completion using a fixed synthetic 503 incident and one runbook chunk from the live RAG index, assembled through a message builder pinned byte-for-byte against the production prompt assembly (`nodes._build_messages`) by a shape-parity test. It SHALL verify parseable, non-placeholder output and at least one chunk citation surviving citation validation, with no bypass or replay flags. Exit status SHALL distinguish success (0), degenerate output (1), unreachable server (2), and environment error (3), printing diagnostics; an unhandled probe failure (import error, code bug) SHALL exit 3 — exit 1 is reserved for "the server answered but the boundary rejected it". Diagnostics SHALL report both the model's raw confidence and the post-validation confidence the policy gate consumes (citation drops halve the latter).

#### Scenario: Probe passes against a healthy endpoint
- **WHEN** the configured LLM produces a valid RCA quoting the runbook chunk
- **THEN** the probe exits 0 and prints the proposed action and the verified citation quote

#### Scenario: Degenerate output fails loudly
- **WHEN** the endpoint returns placeholder or unparseable output for the synthetic incident
- **THEN** the probe exits 1 with diagnostics naming which check failed — distinct from any unreachable-server status

#### Scenario: Unreachable server is distinguished from bad output
- **WHEN** the configured endpoint is down or times out
- **THEN** the probe exits 2, never conflating an outage with degenerate output

#### Scenario: Missing runbook chunk is an environment error
- **WHEN** the live RAG index lacks any runbook chunk for the probe
- **THEN** the probe exits 3 and says so, rather than reporting a model failure
