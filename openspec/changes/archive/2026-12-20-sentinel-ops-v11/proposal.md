# Proposal

## Why

The post-v10 code review (2026-12-20, Run 7 PASS baseline) surfaced four defects worth fixing before they harden. The load-bearing one: the D14 side-effect timeout budget is unreachable as configured — the shared httpx client is constructed without an explicit timeout, so its implicit 5s default fires before the configured `SENTINEL_TOOL_TIMEOUT_SECONDS` (10s). An operator raising the knob changes nothing, and a slow-dependency timeout is misattributed in the operation row as "transport fault mid-call" instead of the budget timeout the design specifies. The other three are hygiene with zero behavior change: a dead `start_db()` that calls a nonexistent SQLAlchemy API (a latent `AttributeError` landmine for whoever wires a lifespan next), a cross-module private reach in telemetry that violates the codebase's own D12 rule, and two dead/duplicated fragments.

## What Changes

- **M-1 — effective side-effect timeout budget (sentinel, behavior change).** New validated knob `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` (default 15.0) with a cross-field boot validator that refuses startup unless the client timeout strictly exceeds `TOOL_TIMEOUT_SECONDS`; `api.py`'s shared client is constructed with the explicit timeout; `handlers.py` gains a defensive `httpx.TimeoutException` branch (UNKNOWN + reconcile-required wording) between the `ConnectTimeout` and generic `TransportError` branches, so an injected client violating the invariant still records honest classification. Two new test pins (relationship proof + defense proof).
- **M-3 — delete dead DB lifecycle functions (person-api, no behavior change).** Remove `start_db()` / `close_db()` at the end of `database.py`: `start_db` calls a nonexistent `AsyncEngine.startup()` (verified against installed sqlalchemy 2.0.51), neither function has a caller repo-wide, and the engine is constructed at import and lives with the process.
- **m-2 — public telemetry accessor (person-api, no behavior change).** Add `concurrency_in_use()` to `app.middleware`; `telemetry.py` consumes it instead of reaching `middleware_module._semaphore` and `Semaphore._value` across modules. Reported values are identical; `_semaphore` keeps its name (tests patch it by name).
- **m-3 — trims (person-api, no behavior change).** Delete the verbatim-duplicated M2 comment block in `workers.py` and the unused `WorkerBase` in `schemas.py`.
- **Explicitly out of scope** (remaining review findings, recorded in triage.md with triggers): M-2 hardcoded `SECRET_KEY`, M-4 missing CI/lint/type gates, m-1 the applied-migration 0003 edit (help_text-only), m-4 the `/test/delay` cap, m-5 CWD-relative person-api config, the deferred implicit-5s client sites (`cli.py` ×3, `graph/workflow.py`, `rag/index.py`), and the unreachable `IntegrityError`→409 handler / schema-constraint decision (person-api has no migration framework).

## Capabilities

### New Capabilities

- None — this change introduces no new capability boundary.

### Modified Capabilities

- `rca-pipeline`: ADDED requirement "Side-effect timeout budget" — the configured budget SHALL be the effective side-effect timeout (the shared client timeout validated above it at config load, refusing boot otherwise), and client timeouts SHALL settle UNKNOWN with reconcile-required wording, never a transport-fault misattribution. The existing "Durable operation records" requirement (timeout → UNKNOWN, no blind retry) is unchanged; the new requirement pins the mechanism that makes its existing scenario true. The other three items are zero-behavior refactors and produce no spec delta.

## Impact

- **Code:** `services/person-api/app/{database,middleware,telemetry,workers,schemas}.py`; `services/aiops-sentinel/aiops_sentinel/{config,api}.py` and `tools/handlers.py`; sentinel test suite (two new pins).
- **Operator-facing:** new env var `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS`; one new boot-failure mode — raising `SENTINEL_TOOL_TIMEOUT_SECONDS` above the client timeout refuses startup naming the invariant (fail-visible, the same posture as the confidence-threshold validator specced under "Policy gate").
- **Contracts:** no schema or migration changes; no API-contract changes; machine contracts (operation statuses, counters, telemetry keys) untouched — only timeout-path error text changes.
- **Risk:** the only behavior change sits on the execute path → gated by the full certify run (Run 7 baseline: PASS, 219s).