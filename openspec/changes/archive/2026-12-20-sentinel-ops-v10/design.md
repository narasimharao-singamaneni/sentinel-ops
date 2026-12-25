# Design: sentinel-ops-v10

Review-driven hardening: six Majors (M1–M6) from the five-lens review, the tree-verified cache-stats defect, dead-dependency removal, and scratch cleanup. See proposal.md — Why for motivation; the spec deltas for the behavior contracts. This design fixes the *how* at signature/pseudocode level — implementation follows the repo's established patterns at each site.

## Context

- Working tree is v2–v9 complete and uncommitted at `8022fa7`; the user owns all commits. Every fix site below was re-read and re-grounded in the current tree (file:line cited per decision).
- Constraints that shape the design:
  - **Zero-mock rule** (`live-integration-tests` spec :9): unit suites may inject deterministic doubles via constructor arguments only — never `unittest.mock.patch` of internals, never testing privates. This forces the test seams in D2 and D6.
  - **macOS bash 3.2.57**: launcher changes (D5) must stay 3.2-compatible.
  - One shared `uv` workspace env; `.venv/bin/python -m pytest` from the repo root is the test invocation.
  - Empirical findings from the review session that this design bakes in: `OTLPSpanExporter` construction never fails on any endpoint value (gRPC resolves lazily) — the otel fallback branch is defensive, not config-triggerable; `json.loads` accepts `NaN`/`Infinity` literals and `1e400` overflows to `inf`, and `json.dumps(allow_nan=False)` raises `ValueError` on all three; `to_dict` reads plain columns and is safe post-commit under `expire_on_commit=False`.
- Exemplars to port, all proven in-tree: `run_all_tests.py` reader-thread + bounded join (:125–163, :197–243), `integration/conftest.py` `stop_children` TERM→KILL escalation (:393–436), `certify.py` `_ACTIVE_CHILDREN` + signal handler (:178–216), `launch_sentinel_ops.sh` `rollback_run` (:47–69).

## Goals / Non-Goals

**Goals:**

- Close both Postgres 500-paths in ingest (M1) and the cache-ordering window (M2) with regression tests on the legs where the fault manifests.
- Make certify's deadline loop unhangable (M3) and its teardown orphan-free on every exit path (M4).
- Make the launcher signal-safe during readiness (M5) and bound the OTEL fallback buffer (M6).
- Make `entries` truthful and bounded (cache-stats defect).
- Remove the three dead dependencies and retire the review scratch from git's view.

**Non-Goals:**

- Everything on the deferred list (connection churn, `Semaphore._value`, dead `WorkerBase`, hardcoded ports, summary-parser nits, `api.py` refactor) — recorded in triage.md, not touched.
- Known flakes (citation fidelity, LLM latency) — prove-and-retry rule unchanged.
- New cache write paths (list/count caching does not exist and is not added — the cache-stats fix does not invent consumers for it).
- Non-finite guards on `dry_run_payload`/`raw_log` (see Risks — residual gap, trigger recorded).

## Decisions

### D1 (M1): type-gate `policy_mode`, re-serialize `roi`/`citations` with `allow_nan=False`

**Decision:** two additions to the shape gate in `apps/openwindow/openwindow/incidents/views.py` (the v9 m20 gate at :82–142), both before any database write:

1. **`policy_mode` type gate** — the current gate (:135–142) length-checks only *if* the value `isinstance(str)`; a non-str value falls through and is stored raw at :196 (`payload.get("policy_mode") or None`), raising at the varchar write on Postgres. New rule at the same site: a present, non-`None`, non-str `policy_mode` → 400 naming `policy_mode`. `None`/absent stays the documented legacy null case; strings keep the length-only passthrough contract (unknown-but-within-limit mode is data).

2. **Non-finite guard** — after the existing shape checks (:112–120), re-serialize each of `roi` and `citations` with `json.dumps(value, allow_nan=False)`; a `ValueError` → 400 naming the offending field. This single canonical check catches all three fault shapes: the `NaN` literal, the `Infinity` literal (Python's parser accepts both via default `parse_constant`), and overflow-to-infinity (`1e400` → `inf`, which no literal-based check sees — verified empirically). Per-field (not whole-body) re-serialization because the contract requires naming the offending field, and `roi`/`citations` are the locked scope.

```text
# views.py shape gate, after the existing citations/roi shape checks:
for field, value in (("roi", roi), ("citations", citations)):
    if value is not None:
        try: json.dumps(value, allow_nan=False)
        except ValueError: return 400 f"{field} must not contain NaN or Infinity"
# policy_mode gate (replaces the isinstance-guarded length block):
if policy_mode is not None and not isinstance(policy_mode, str):
    return 400 "policy_mode must be a string"
# ... existing length check for str values unchanged
```

Ordering note: the non-finite guard runs after the array/object shape checks (a non-list `citations` is already rejected by name), so the error always names a field whose shape is valid but whose numbers are not finite.

**Alternatives considered:**

- *Whole-body re-serialization* (one `json.dumps(payload, allow_nan=False)` after parse): closes `dry_run_payload`/`raw_log` too, but cannot name the offending field — the spec contract requires the field name. Rejected.
- *Recursive float scan for `math.isfinite`*: equivalent coverage, more code, and still needs per-field attribution. Re-serialization is the canonical check. Rejected.
- *`json.loads(..., parse_constant=raise)`*: catches the literals but **not** `1e400` overflow (parses to `inf` silently) — verified empirically. Rejected as insufficient.

**Trade-offs:** `dry_run_payload`/`raw_log` remain unguarded jsonb passthrough paths (Risks). The gate adds two `json.dumps` calls per ingest — microseconds at this scale.

### D2 (M2): commit inside the handler before invalidation; cache-ops injection seam for the ordering test

**Decision:** in `services/person-api/app/workers.py`, move the commit inside both mutation handlers *before* the invalidation:

```text
update_worker (:99-114):   flush + refresh (IntegrityError -> 409, unchanged)
                           -> await session.commit()          # NEW
                           -> if cache_enabled: invalidate_worker(key)
                           -> WorkerOut(**worker.to_dict())   # safe: expire_on_commit=False
delete_worker (:125-132):  delete + flush -> await session.commit()   # NEW
                           -> if cache_enabled: invalidate_worker(key)
```

The `get_session` teardown commit (`database.py:33–42`) degrades to a no-op for these routes — no ordering subtleties, minimal diff. `create_worker` is unchanged: a brand-new id can have no cache entry (404s are never cached — spec-locked), so there is nothing to invalidate.

**Why this closes the window:** with invalidation before commit (the bug), a reader arriving in the invalidate→teardown-commit window misses the cache, queries the DB under READ COMMITTED, sees the *pre-mutation* committed state, and caches it — the entry then lives a full TTL (600s) after the mutation commits. With commit-then-invalidate, every repopulation reads committed data. (The textbook cache-aside race — a reader that queried pre-commit and caches *after* the invalidation — is inherent to cache-aside without versioning and out of scope; the deterministic window is what M2 fixes.)

**Test seam (zero-mock rule):** the ordering regression cannot be proven sequentially — with ASGITransport, the dependency teardown commits before the PUT response reaches the client, so update→read passes even with the bug. A concurrency test is flaky by nature. The sanctioned seam is constructor injection: `create_worker_router` gains an optional keyword `cache_ops` (default `None` → the module-level cache functions, production behavior unchanged); the test injects a recording double whose `invalidate_worker` hook opens an **independent** session and records the worker row as visible at invalidation time:

```text
create_worker_router(worker_status, *, cache_enabled=False, default_limit=20, cache_ops=None)

# ordering test: PUT update name via the test app; the recording double's
# invalidate hook reads the row through its own session.
#   sees NEW name  -> commit preceded invalidation (fixed behavior)
#   sees OLD name  -> invalidation raced the uncommitted write (bug)
# Deterministic on both engines: an uncommitted write is invisible to a
# separate connection under SQLite's journal and Postgres READ COMMITTED.
```

Freshness contract tests (update→read returns new state; delete→read returns 404) run on the normal `cache_enabled=True` app — they lock the spec scenarios even though they pass pre-fix. The failed-mutation spec scenario is satisfied by construction: invalidation is textually after the commit in the same handler body, and the 409 path raises before reaching it — no test double needed.

**Alternatives considered:**

- *Background-task invalidation after the response*: FastAPI background tasks run after the response but their ordering vs. dependency teardown is subtle; the explicit commit is smaller and unambiguous. Rejected.
- *Concurrent reader/writer test with the real cache*: timing-dependent flake in a suite that must stay deterministic. Rejected.
- *Inject the session instead of cache ops*: the ordering question is commit-vs-invalidate; observing both requires the cache-side hook anyway, and the session comes from the `get_session` dependency. The cache-ops seam is the smaller change. Rejected.

### D3 (M3): reader-thread + bounded join for certify's suite execution

**Decision:** `certify.py run_test_suites` (:464–554) currently does `for line in proc.stdout:` (:486) with the deadline check (:487–489) running *between* lines — a child that stops producing output blocks the read forever and the 3600s deadline never fires. Port the proven `run_all_tests.py` shape (:197–243):

```text
# run_test_suites, replacing the direct iteration:
reader = Thread(target=_drain_to_queue, args=(proc.stdout, line_queue), daemon=True)
# _drain_to_queue: for line in stream: line_queue.put(line); finally put(SENTINEL)
main loop:
    deadline = monotonic() + 3600
    while True:
        if monotonic() > deadline: timed_out = True; break
        try: line = line_queue.get(timeout=0.5)
        except Empty:
            if proc.poll() is not None and line_queue.empty(): break  # exited + drained
            continue
        if line is SENTINEL: break
        ...existing per-line parsing unchanged...
```

Live streaming and the existing header/summary regex parsing are preserved; the deadline now fires regardless of child silence. On deadline, the existing `finally` (upgraded by D4) kills the process group.

**Alternatives considered:**

- *`proc.communicate(timeout=...)`*: bounded, but buffers until child exit — loses certify's live per-line progress output and the streamed per-suite parsing. Rejected.
- *Signal-based watchdog (alarm timer)*: more moving parts, platform-sensitive. The reader-thread pattern is already proven in-tree twice. Rejected.

### D4 (M4): escalation everywhere + cascade the kill into suite groups

**Decision:** three coordinated changes, all reusing in-tree proven mechanisms:

1. **certify `finally` escalates** (:514–520 today: one `killpg 15`, `wait(15)`, swallow): route the master-runner child through `harness.stop_children({"test-suites": proc})` — the `integration/conftest.py:393–436` TERM→KILL escalation (killpg TERM, wait, killpg KILL, report-never-raise). Register the proc in `_ACTIVE_CHILDREN["test-suites"]` before the stream loop and pop it in `finally`, so certify's existing signal handler (:186–216, already calling `harness.stop_children` over `_ACTIVE_CHILDREN`) covers a signal mid-suite with the same escalation.
2. **`run_all_tests.py` gains a signal trap**: suites run with `start_new_session=True` (:205) — certify's killpg over the *runner's* group never reaches a running suite's group, and the runner has no trap of its own today, so any kill of it orphans the live suite (and the services it spawned on 8001–8003). Install INT/TERM handlers at startup: the handler cascades `_kill_process_group` (:136–146, the runner's existing killpg helper) over the currently running suite (tracked in a module-level `_CURRENT_PROC`, set around each suite Popen), then exits non-zero via `SystemExit` — remaining suites are skipped.
3. **certify's own tracked children keep the existing handler** — no change to :186–216 beyond what (1) feeds it.

```text
# run_all_tests.py
_CURRENT_PROC: Popen | None = None
def _on_signal(signum, _frame):
    if _CURRENT_PROC and _CURRENT_PROC.poll() is None:
        _kill_process_group(_CURRENT_PROC)
    raise SystemExit(128 + signum)   # runs in main thread; skips remaining suites
signal.signal(signal.SIGINT, _on_signal); signal.signal(signal.SIGTERM, _on_signal)
```

**Trade-off (recorded):** a killed standalone `run_all_tests.py` SIGKILLs the suite group, so the integration conftest's session teardown (temp-DB drop) does not run — an orphan *temp database* is possible on that path (processes, which M4's spec governs, are clean; certify-invoked runs are covered by certify's own best-effort DB drop, :193–216). Trigger for a follow-up: any orphaned test DB observed → add signal handling to the conftest session teardown.

**Alternatives considered:**

- *certify kills suite groups directly*: certify cannot see inside the runner's sessions; the cascade must originate in the runner. Rejected.
- *TERM-only escalation in certify's finally (status quo)*: a child that ignores TERM orphans — the exact fault M4 fixes. Rejected.

### D5 (M5): trap INT/TERM into `rollback_run` around the launch sequence

**Decision:** `scripts/launch_sentinel_ops.sh` — `rollback_run` (:47–69) already does the right thing (reverse-order stop of `RUN_STARTED` via pidfiles, TERM→KILL, pidfile removal) and pidfiles are written *before* each readiness wait (:120–127), so a signal during `wait_ready` (:92–101, 30s deadline) has everything it needs. The fix is wiring:

```text
# after abort_launch's definition, before the first start_service:
on_launch_signal() {
  trap - INT TERM                 # a second signal must not re-enter rollback
  echo "launcher: received signal — rolling back services started by this run" >&2
  rollback_run
  exit 1                          # non-zero per spec; matches abort_launch
}
trap on_launch_signal INT TERM
# ... launch sequence + readiness waits ...
# after the stack-running banner:
trap - INT TERM                   # post-banner, signals are no longer the launcher's problem
```

bash 3.2-compatible: plain `trap`/`trap -`, no bash-4 arrays in the handler, `rollback_run`'s existing `${#RUN_STARTED[@]}` loop is safe on an empty array. Signal delivery during the foreground `curl -m 2` / `sleep 0.5` polls is deferred by bash until the command returns — rollback completes within ~2s of the signal, acceptable. `set -euo pipefail` is unaffected (the handler exits explicitly).

**Alternatives considered:**

- *Trap only inside `wait_ready`*: three call sites, three installs; one trap around the whole sequence covers migrations-adjacent edges and the pidfile-write window too. Rejected.
- *Exit 128+signum*: conventional, but the launcher's existing abort path exits 1 and the spec says only "non-zero". Consistency wins. Rejected.

### D6 (M6): bounded fallback exporter behind a public factory seam

**Decision:** `services/person-api/app/otel.py` — the production fallback (:44–50) shares the module-level `_test_exporter` (an `InMemorySpanExporter()` with `max_spans=None` — unbounded deque, verified in the installed SDK) and the comment at :49 ("fall back to in-memory if OTLP is unreachable at startup") misdescribes the branch: `OTLPSpanExporter` construction never fails on any endpoint value (gRPC resolves lazily — verified empirically), so the branch is defensive. Changes:

1. **Own bounded exporter for the fallback** — a module-level constant `_FALLBACK_MAX_SPANS = 1024`; the fallback builds its own `InMemorySpanExporter(max_spans=_FALLBACK_MAX_SPANS)` instead of sharing `_test_exporter` (test-mode capture stays exactly as-is — tests assert on every span they produce).
2. **Public activation seam** — extract the fallback body into a public `activate_span_fallback(provider)` (logs a warning naming the fallback, adds the `BatchSpanProcessor` with the capped exporter); `configure_tracer`'s `except` branch calls it. The seam exists because the branch cannot be triggered through config — the test needs an importable public entry point (zero-mock rule: constructor/public injection only, never patching `OTLPSpanExporter`).
3. **Comment corrected** to describe the real behavior: defensive fallback for OTLP setup failure, bounded buffer, warned.

Test: call `activate_span_fallback` with a fresh `TracerProvider`, produce more than `_FALLBACK_MAX_SPANS` spans through it, assert retention ≤ cap (oldest evicted) and the warning via `caplog`.

**Alternatives considered:**

- *Cap the shared `_test_exporter`*: one-line change, but couples production-fallback bounding to test-mode capture semantics — a future test producing >cap spans would silently lose assertions. Rejected.
- *Trigger the fallback via a bad endpoint in a test*: impossible — construction never fails (verified). Rejected.

### D7 (cache-stats): expiry bookkeeping, pruned at stats time

**Decision:** `services/person-api/app/cache.py` — the verified defect is **overcounting**: `set_worker` (:28–30) adds every key to `_tracked_keys`, but TTL-expired entries leave the aiocache store while the key stays in the set forever — `entries` (:69) keeps reporting dead entries and the set grows unbounded (verified empirically: entry expired, `entries` still 1). Undercounting is impossible in the current tree — `set_worker` is the sole write path and always tracks. Fix:

```text
_tracked_keys: set[str]            ->  _tracked: dict[str, float]   # key -> monotonic expiry
set_worker:      _tracked[key] = time.monotonic() + ttl
invalidate_worker: _tracked.discard(key)                            # unchanged semantics
flush_all:       _tracked.clear()                                   # unchanged semantics
cache_stats:     now = time.monotonic()
                 prune keys with expiry <= now   (fixes growth at every stats read)
                 entries = len(_tracked)                            # truthful count
```

`cache_stats` stays **sync** — both call sites (`telemetry.py:32`, `flush_all` :47) are unchanged. The recorded expiry derives from the same `ttl` value aiocache uses, so the count is truthful to TTL granularity; any residual millisecond drift self-heals on the next stats read.

**Alternatives considered:**

- *Probe the live store per key in `cache_stats`* (`await _cache.get(k) is not None`): maximally truthful (single source = the store), but forces `cache_stats` async (signature churn at both call sites) and O(n) cache gets per read. At telemetry cadence (once per certify reconcile + tests) either is fine; the sync option is the smaller diff. Rejected.
- *Private access to aiocache's store (`len(_cache._store)`)*: violates cache.py's own D12 philosophy ("no cross-module private reaches"). Rejected.

**Trade-off:** pruning happens at stats reads, so between reads the set can hold dead keys — bounded by distinct keys written (same order as the cache itself, keys are small strings). Acceptable.

### D8: dead dependencies + scratch retirement

**Decision:**

- **Dependencies:** drop `django-ninja`, `requests`, `openai` from `pyproject.toml` :11/:13/:20. Zero importers was grep-verified at proposal time; the implementation re-verifies across `apps/`, `services/`, `scripts/`, `integration/` (including member `pyproject.toml`s for re-declarations) before removal, then `uv sync --all-packages` + full suite green. Transitive consumers (if any package needs them internally) keep working — removal is of *direct* deps only.
- **Scratch:** `tmp/probe_53_*.py` already lives in `tmp/` (untracked). Add `tmp/` to `.gitignore` (verify not already covered) — non-destructive retirement; the probe scripts remain on disk for reference. `reports/certification-*.md` generated artifacts stay untracked as today.

**Alternatives considered:** deleting the probe files — rejected; gitignore is non-destructive and the probes document the review session.

## Risks / Trade-offs

### Residual jsonb passthrough paths (M1 scope boundary)

**Risk:** `dry_run_payload` (:186) and `raw_log` (:189) are also passthrough writes; a non-finite float inside them still 500s on Postgres. Outside the locked M1 scope (`roi`/`citations`).

**Mitigation:** recorded as a future-refactor note in triage.md with an explicit trigger — any 500 of this shape in logs, or the next ingest-contract change, extends the D1 guard to those fields (the per-field re-serialization pattern drops in directly).

### Commit point moves earlier (M2)

**Risk:** committing inside the handler means a post-flush commit failure would surface as a 500 instead of the teardown path absorbing it. After a successful `flush`, a commit failure requires deferred constraints — the `Worker` table has none (PK only, plus two non-unique indexes, `models.py:26–29`), so the path is effectively unreachable.

**Mitigation:** the `IntegrityError` guard stays around flush/refresh as-is; no new failure surface in practice. Verified against both engines' test legs.

### Runner thread in certify (M3)

**Risk:** a daemon reader thread is new machinery in certify; a missed SENTINEL would hang the main loop's `get`.

**Mitigation:** the main loop also checks `proc.poll()` + queue emptiness each iteration, and the deadline is checked every 0.5s regardless — the loop terminates on child exit, silence, or deadline, never on thread bookkeeping alone.

### Signal timing in the launcher (M5)

**Risk:** bash defers trap execution until the foreground command (`curl -m 2`, `sleep 0.5`) returns — rollback can lag the signal by ~2s; a signal arriving *between* pidfile write and `RUN_STARTED` append is not covered (there is no such window: both happen in the same subshell block, :120–127).

**Mitigation:** 2s lag is within the spec's "rolls back before the launcher exits"; the re-entry guard (`trap -` first line of the handler) makes a second signal safe.

### Orphan temp DB on killed standalone runs (M4 boundary)

**Risk:** SIGKILLing a suite group skips the integration conftest's temp-DB drop.

**Mitigation:** recorded with trigger in D4; certify-invoked runs are covered by certify's best-effort drop. Process orphans — the M4 contract — are clean on every path.

### Dependency removal surface (D8)

**Risk:** a missed importer (dynamic import, plugin entry point) breaks at runtime, not at `uv sync`.

**Mitigation:** implementation re-greps including string-literal imports and member manifests; the full suite (which exercises every service) runs after removal. All three packages are large, well-known leaves — `openai` was the LLM client era's dependency, superseded by raw `httpx` calls against omlx.

## Migration Plan

No data migrations, no schema changes, no config changes. Deployment is: apply the code changes → `uv sync --all-packages` (lock churn from the three removed deps) → full suite green → one certify run to prove TEST SUITES + teardown behavior end-to-end. Rollback is `git revert` of the change's commits (user-owned).

## Open Questions

None — every decision above is resolved against tree-verified facts. The two recorded triggers (D1 residual fields, D4 orphan temp DB) are future-refactor notes, not open design questions.