# Spec Delta

## ADDED Requirements

### Requirement: Side-effect timeout budget

The configured `SENTINEL_TOOL_TIMEOUT_SECONDS` (default 10) SHALL be the effective per-attempt side-effect timeout. The shared HTTP client timeout SHALL be configurable via `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` (default 15.0) and SHALL be validated at config load: a value that does not strictly exceed the tool budget MUST refuse service startup naming both values — a silently capped budget is the misconfiguration this requirement exists to prevent.

#### Scenario: Boot refused when the client timeout does not cover the budget
- **WHEN** `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` is set at or below `SENTINEL_TOOL_TIMEOUT_SECONDS` — including raising the tool budget above the client timeout
- **THEN** the service refuses startup with an error naming both values and the invariant; the misconfigured service never runs

#### Scenario: A slow dependency consumes the full configured budget
- **WHEN** a side-effect target responds slower than `SENTINEL_TOOL_TIMEOUT_SECONDS` but within the client timeout
- **THEN** the attempt waits the full configured budget and settles UNKNOWN with an error naming `SENTINEL_TOOL_TIMEOUT_SECONDS` — not at an implicit client default, and not as a transport fault

### Requirement: Client-timeout classification

A client timeout that fires before a side effect confirms SHALL settle the attempt and operation UNKNOWN with reconcile-required wording, never a transport-fault misattribution: the outcome is unproven and reconciliation is required either way. The guarantee SHALL hold for any injected client, including one whose timeout does not cover the tool budget.

#### Scenario: An injected client with a sub-budget timeout is classified honestly
- **WHEN** an injected side-effect client's timeout fires at or below the tool budget before confirmation
- **THEN** the attempt and operation settle UNKNOWN with reconcile-required wording — never "transport fault" — and reconciliation is queued as for any timeout