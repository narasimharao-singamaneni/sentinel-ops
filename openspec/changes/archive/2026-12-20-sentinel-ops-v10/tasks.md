# Tasks

Scope locked by the user (2026-12-19): M1–M6 + the tree-verified cache-stats defect + dead-dep removal + scratch cleanup. Deferred items are recorded in `triage.md` — not touched here. Known flakes (citation fidelity, LLM latency) stay prove-and-retry. The user owns all commits. Test invocation: `.venv/bin/python -m pytest <path> -q` from the repo root (`snip` is not on this host).

## 1. M1 — ingest never-500 on Postgres (openwindow)

- [x] 1.1 Add the `policy_mode` type gate to the shape gate in `apps/openwindow/openwindow/incidents/views.py` (present, non-`None`, non-str → 400 naming `policy_mode`; absent/null legacy case and string length-only passthrough unchanged, per design D1). Verify: openwindow unit tests — `policy_mode` as number/list/object → 4xx + no row written; string modes (known and unknown, within limit) still ingest; null/absent still land as null
- [x] 1.2 Add the non-finite guard (per-field `json.dumps(allow_nan=False)` on `roi` and `citations`, after the existing shape checks; `ValueError` → 400 naming the field, per design D1). Verify: openwindow unit tests — `roi`/`citations` carrying `NaN`, `Infinity`, and `1e400` → 4xx naming the field, no row written; finite payloads unchanged; the docstring's never-500 list gains both gates
- [x] 1.3 Extend `integration/tests/test_e2e_ingest_validation.py` (the live-Postgres leg created in v6) with the M1 payloads: non-str `policy_mode`, NaN/Infinity/`1e400` in `roi` and `citations`. Verify: the leg runs against live Postgres (`postgresql://localhost:5432/person_api` reachable; suite skips cleanly when absent) and every payload returns 4xx with no row — the pre-fix 500s are gone

## 2. M2 — cache invalidation after commit (person-api)

- [x] 2.1 Move the commit inside `update_worker`/`delete_worker` in `services/person-api/app/workers.py` before `invalidate_worker` (design D2; flush/IntegrityError-409 handling unchanged; `create_worker` untouched). Verify: existing person-api suite green (update/delete endpoints, 409 path, 404 path unchanged)
- [x] 2.2 Add the `cache_ops` injection seam to `create_worker_router` (default `None` → module-level cache functions, production behavior unchanged) and the ordering test: recording double whose `invalidate_worker` hook reads the row through an independent session — sees the NEW name (commit preceded invalidation). Verify: the ordering test fails against the pre-fix ordering (invalidate-before-commit) and passes after; no `unittest.mock.patch` anywhere (zero-mock rule)
- [x] 2.3 Add the freshness contract tests on the normal `cache_enabled=True` app: update→read returns the updated state; delete→read returns 404. Verify: both pass and lock the spec scenarios (they pass pre-fix by construction — the ordering test in 2.2 is the regression proof)

## 3. Cache-stats correctness (person-api)

- [x] 3.1 Replace `_tracked_keys` with expiry bookkeeping in `services/person-api/app/cache.py` (`dict[key → monotonic expiry]`; set at `set_worker`, discard at `invalidate_worker`, clear at `flush_all`; `cache_stats` prunes elapsed keys then counts — sync signature kept, both call sites unchanged, design D7). Verify: new test — set an entry with a 1s TTL, after expiry `entries` drops by one and the backing bookkeeping no longer holds the key; existing `test_telemetry_cache.py` + `test_remediation.py` (flush → `entries == 0`) stay green

## 4. M3/M4 — certify deadline + orphan-free teardown (scripts)

- [x] 4.1 Port the reader-thread + bounded-join shape into `certify.py run_test_suites` (daemon drain thread + SENTINEL, deadline checked every iteration, `proc.poll()` exit detection, per-line parsing unchanged — design D3). Verify: targeted harness — a stub child that prints one line then sleeps past a short deadline triggers the deadline, kills its process group, and the section records the timeout; the normal `run_all_tests.py` invocation streams and parses identically (header/summary regexes)
- [x] 4.2 Escalate certify's suite-child teardown: register the master-runner proc in `_ACTIVE_CHILDREN["test-suites"]`, route the `finally` through `harness.stop_children` (TERM→KILL, report-never-raise), pop in `finally` (design D4). Verify: SIGTERM certify mid-TEST-SUITES → tracked children stopped with escalation, no orphaned process or port holder remains (`lsof -i :8001-8003` clean, no stray pytest in `ps`)
- [x] 4.3 Add the signal trap to `scripts/run_all_tests.py`: `_CURRENT_PROC` tracked around each suite Popen; INT/TERM handler cascades `_kill_process_group` over the running suite then exits non-zero (design D4). Verify: run the master runner, SIGTERM it during the first suite → the suite's process group dies (no orphaned pytest/service), runner exits non-zero, remaining suites skipped

## 5. M5 — launcher signal atomicity (bash)

- [x] 5.1 Install `on_launch_signal` (re-entry guard, message, `rollback_run`, `exit 1`) trapped on INT/TERM before the first `start_service`; `trap - INT TERM` after the banner — bash 3.2-compatible, per design D5. Verify: negative run — start the launcher, `kill -TERM` during the readiness wait → services this run started are stopped via pidfiles, pidfiles removed, exit non-zero, no banner; positive run — normal launch unchanged (banner, pidfiles, stop script)

## 6. M6 — bounded telemetry fallback (person-api)

- [x] 6.1 Add `activate_span_fallback(provider)` to `services/person-api/app/otel.py` (public seam: warning log naming the fallback + `BatchSpanProcessor` over a dedicated `InMemorySpanExporter(max_spans=_FALLBACK_MAX_SPANS)` — `_test_exporter` untouched); `configure_tracer`'s except branch calls it; correct the stale comment (design D6). Verify: new test — activate the fallback on a fresh provider, produce more than `_FALLBACK_MAX_SPANS` spans, retention ≤ cap with oldest evicted, warning captured via `caplog`; existing test-mode span tests green

## 7. Dependencies + scratch

- [x] 7.1 Re-verify zero importers of `django-ninja`, `requests`, `openai` (grep across `apps/`, `services/`, `scripts/`, `integration/`, including string-literal imports and member `pyproject.toml` re-declarations), then remove the three lines from `pyproject.toml` and run `uv sync --all-packages`. Verify: grep clean, lock regenerated, full suite green (`.venv/bin/python -m pytest apps/openwindow/tests services/person-api/tests -q` and the rest of the suites)
- [x] 7.2 Add `tmp/` to `.gitignore` (verify not already covered; `tmp/probe_53_*.py` stays on disk — non-destructive). Verify: `git status` no longer lists the probe files; `reports/certification-*.md` handling unchanged

## 8. Integration check

- [x] 8.1 Full-suite pass: `.venv/bin/python -m pytest` across all suites from the repo root (person-api, openwindow, integration against live Postgres, chaos) — zero failures, known flakes prove-and-retry per the standing rule
- [x] 8.2 One full `scripts/certify.py` run: TEST SUITES section streams and parses all five suites, teardown leaves no orphans, verdict computed; evidence recorded in the run's report
- [x] 8.3 Confirm `triage.md` (delivered with this change) stays accurate through implementation — fix-set rows land, deferred rows untouched, the two recorded triggers (D1 residual jsonb passthrough fields, D4 orphan temp DB on killed standalone runs) still match the tree at archive time

## Workflow follow-up

- The user owns the commit pass — do not commit or push.
- After user approval: archive via the openspec archive workflow (sync deltas → `2026-12-XX-sentinel-ops-v10`).