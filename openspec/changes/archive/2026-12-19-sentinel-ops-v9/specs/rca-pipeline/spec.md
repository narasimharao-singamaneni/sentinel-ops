# rca-pipeline Spec Delta

## ADDED Requirements

### Requirement: Incident raw-log consumption
Sentinel's two incident-history consumers — the incident-resolution corpus source (`rag/index.py`, the EXECUTED-incident knowledge docs) and the `get_trace_context` MCP tool (its trace-id-in-log search and `raw_log_excerpts`, which the trimmed poll payload left permanently empty) — SHALL obtain raw log text through openwindow's on-demand evidence endpoint `GET /dashboard/incidents/{id}/raw-log/` (the v8 wire path), NOT from the dashboard poll payload, whose light field set no longer carries `raw_log`. An incident whose raw log is null or retention-pruned SHALL degrade honestly: the consumer omits the excerpt (marked as unavailable, never fabricated) and still contributes the incident's other fields (root cause, target resource, status, confidence, timestamps) to the corpus doc or tool result. The evidence fetch is best-effort per incident: an unreachable endpoint or a 404 SHALL NOT fail the reindex, the corpus build, or the tool call — the incident is indexed or returned without its excerpt, and the fetch failure is logged.

#### Scenario: Live raw log rides into the corpus and the tool result
- **WHEN** an EXECUTED incident with a stored raw log is indexed or listed
- **THEN** the consumer fetches the log from the evidence endpoint and includes the truncated excerpt exactly as the pre-v8 behavior produced from the poll payload

#### Scenario: Pruned log degrades, never fabricates
- **WHEN** the referenced incident's raw log is null or pruned by retention
- **THEN** the corpus doc or tool result carries the incident without an excerpt (marked unavailable) and keeps every other field; no log text is invented

#### Scenario: Evidence endpoint unreachable does not fail the consumer
- **WHEN** the evidence endpoint is unreachable or 404s during a reindex or a `get_trace_context` call
- **THEN** the incident is still indexed or returned without its excerpt, the reindex or tool call succeeds, and the fetch failure is logged