## ADDED Requirements

### Requirement: Backfilled events produce honest ROI
The live suite SHALL include a backfill scenario: it SHALL post an analyze event whose `timestamp` is hours in the past and assert the returned ROI's `agent_seconds` reflects the request's actual processing budget (bounded by the tool timeout plus the LLM budget), not the stamp delta, and that `time_saved_minutes` is not driven strongly negative by the stale stamp alone.

#### Scenario: Stale stamp does not book hours of agent time
- **WHEN** the harness posts an event timestamped hours before now and the analysis completes
- **THEN** the analyze response's roi reports `agent_seconds` within the request's actual processing budget and the cumulative time saved for the run does not go negative solely because of the stale stamp