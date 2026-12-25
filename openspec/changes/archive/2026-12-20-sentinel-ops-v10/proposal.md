# Proposal

## Why

The delivered five-lens code review found no Criticals but six Majors: two 500-paths that break ingest's never-500 contract on live Postgres (non-str `policy_mode` truncates the varchar; non-finite floats poison the jsonb), a cache-invalidation ordering bug that can publish stale cache entries from uncommitted data, two hang-forever paths in the certification tooling (an unbounded `subprocess.run` join and a teardown that skips SIGKILL escalation), a launcher whose readiness-wait signal kills the launcher and orphans every service it started, and an unbounded in-memory span buffer on the OTEL fallback. Plus one confirmed functional defect the review surfaced: the cache-stats `entries` count never drops TTL-expired keys — `entries` keeps counting dead entries forever and the tracking bookkeeping grows unbounded (tree-verified: the tracked-keys set retains expired keys; no expiry pruning exists). The dependency set also carries three packages nothing imports. All six Majors plus the cache-stats fix are in scope; the remaining review findings are deferred with recorded rationale to keep v10 tight.

## What Changes

- **M1 — ingest never-500 closed on Postgres**: the shape gate rejects non-str `policy_mode` alongside the existing enum check, and re-serializes the `roi`/`citations` payloads with a non-finite guard (`json.dumps(allow_nan=False)`) so NaN/Infinity — including `1e400` overflow, which slips past `parse_constant` — are rejected with a 400 naming the offending field before the jsonb write. Tests on both the SQLite leg and the live-Postgres integration leg.
- **M2 — cache invalidation after commit**: `update_worker`/`delete_worker` commit inside the handler before `invalidate_worker`, so a fresh read can never populate the cache from uncommitted data; the request-teardown commit degrades to a no-op. Ordering proven by tests without mocking internals (zero-mock rule).
- **M3 — certify runner deadline**: the `run_all_tests.py` execution inside certify gets the master runner's reader-thread + bounded-`join(timeout)` shape (run_all_tests.py:197–243) so a silent suite child cannot hang the deadline loop — today certify's `for line in proc.stdout` blocks on the read and the deadline only fires between lines.
- **M4 — certification teardown escalation + no orphans**: certify's `finally` routes tracked children through the existing TERM→KILL escalation (`harness.stop_children`); certify's test-suites child is registered in `_ACTIVE_CHILDREN`; `run_all_tests.py` gains a signal trap that cascades the kill to its suite group so a killed runner never leaves a live service behind.
- **M5 — launcher signal atomicity**: `rollback_run` trapped around the readiness wait (INT/TERM → rollback of every service this run started, non-zero exit); trap removed after the banner. macOS bash 3.2-compatible.
- **M6 — bounded telemetry fallback**: the OTEL fallback's shared `InMemorySpanExporter` gets a `max_spans` cap (no longer an unbounded deque), the fallback logs a warning once, and the stale "constructs OTLPSpanExporter" comment is corrected to describe the real behavior.
- **Cache-stats correctness**: `entries` stops counting TTL-expired entries — the tracked-keys bookkeeping records each entry's expiry and prunes elapsed keys when stats are read, so the count reflects the cache the service actually holds and the bookkeeping stops growing without bound. Tree-verified defect: expired keys were retained forever (`entries` kept reporting dead entries; the backing set grew unbounded).
- **Dead dependency removal**: drop `django-ninja`, `requests`, `openai` from `pyproject.toml` (zero importers, grep-verified at proposal time; re-verified at implementation time).
- **Scratch cleanup**: `tmp/` ignored in `.gitignore`; the `tmp/probe_*.py` review-scratch files leave the working tree (moved under the ignored dir, not deleted).

Deferred with recorded rationale (no spec change): connection churn in `llm/client.py`/`views.py`, `asyncio.Semaphore._value` reliance, dead `WorkerBase`, hardcoded ports 8001–8003, `run_all_tests.py` summary-parser nits, `api.py` refactor. Known flakes (citation fidelity, LLM latency) stay prove-and-retry per the established rule.

## Capabilities

Modified capabilities (spec deltas):

- `incident-dashboard`: M1 — the Ingest response contract requirement's shape-validation paragraph gains non-finite-float rejection and the type-of-`policy_mode` rejection, with two new scenarios (Postgres-leg proof).
- `scale-certification`: M2 (ADDED — worker-cache freshness after mutation; the review found no existing requirement covers cache-invalidation ordering), M3+M4 (MODIFIED — Certification runner gains the bounded suite join and the escalation/no-orphans teardown), M6 + cache-stats (MODIFIED/ADDED — person-api observability: bounded fallback exporter and a truthful `entries` count; the cache-telemetry requirement at spec.md:69–78 is the home precedent).
- `local-runtime`: M5 — Launcher failure atomicity gains the signal-trap guarantee around the readiness wait.

New capabilities: none — every change modifies an existing durable behavior.

## Impact

- **Code**: `apps/openwindow/openwindow/incidents/views.py` (M1), `services/person-api/app/workers.py` + `app/cache.py` (M2, cache-stats), `scripts/certify.py` + `scripts/run_all_tests.py` (M3/M4), `scripts/launch_sentinel_ops.sh` (M5), `services/person-api/app/otel.py` (M6), `pyproject.toml` (dead deps), `.gitignore` (scratch).
- **Tests**: person-api unit suite (M2 ordering, cache-stats, M6 exporter), openwindow unit + `integration/tests/test_e2e_ingest_validation.py` (M1 both legs), script-level manual verification for M3/M4/M5 (runner/launcher behavior has no harness; verify by targeted runs).
- **Specs**: three capability deltas as above; no renames, no removals.
- **Out-of-band**: the working tree is uncommitted at HEAD `8022fa7` (v2–v9 + implementations + archives); the commit pass stays with the user. `reports/certification-*.md` generated artifacts stay untracked as today.