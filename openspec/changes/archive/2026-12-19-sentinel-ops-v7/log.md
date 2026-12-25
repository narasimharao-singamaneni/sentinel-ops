# Implementation log — sentinel-ops-v7

Date: 2026-12-18. Scope: M7 (enforceable runner timeouts) + M8 (chaos harness
signal honesty + corpus sync). All work is uncommitted on `main` alongside the
v2–v8 remediation delta — commits are user-owned and were NOT made by the agent.

## Task 1.1 — Enforceable runner timeouts (M7)

`scripts/run_all_tests.py` rewritten:

- Suite children spawn with `start_new_session=True` (own process group).
- Stdout is drained in a worker thread (`_read_child_output`); the main thread
  joins on a deadline derived from the suite budget — never a blocking
  read-til-EOF that defers the timeout past the child's lifetime.
- On expiry: `os.killpg(os.getpgid(proc.pid), SIGKILL)` kills the whole group
  (`_kill_process_group`), the reader is joined under a bounded grace
  (`READER_JOIN_GRACE = 2.0` — the dead child's pipe EOF unblocks it), then the
  child is reaped (`_reap`). A child that lingers after EOF is group-killed too.
- TIMEOUT verdict shape unchanged (returncode -1); PASS/FAIL/SKIP paths untouched.

New `scripts/test_run_all_tests.py` (run with `uv run pytest
scripts/test_run_all_tests.py -v` from repo root): hung-child TIMEOUT within
budget + process group dead + port re-bindable; PASS/FAIL/SKIP verdicts;
absent-tests-dir skip. **5 passed in 4.15s.**

Note: the suite dicts passed to `run_suite` must include a `description` key —
the suite header print reads `suite['description']`. The first draft of the
test fixture missed it (KeyError); fixed in the test, runner untouched.

## Task 2.1 — Harness rename (M8)

`chaos/harness.py`: docstring rewritten as a declaration contract (declared
expected signals keyed to the scenario's observable outcome, validated by the
test suite against the real span exporter — never a claim of
harness-detected telemetry). `otel_signals` → `expected_signals` at all 11
result-dict sites. The declared literals stay inside the scenario bodies
(corpus extraction is value-based/key-agnostic, so nothing else moves).

## Task 2.2 — Telemetry-backed assertions (M8)

`chaos/test_chaos_harness.py` rewritten around a corroboration contract:

- `assert_outcome_corroborated(result, exporter)` checks three clauses against
  the real `InMemorySpanExporter`: (1) every status code the scenario claims
  appears on an exported SERVER span's `http.status_code`; (2) every served
  5xx span is `StatusCode.ERROR` (the `OtelStatusMiddleware` contract);
  (3) declared signals match the observed path — a 5xx outcome must declare an
  error-family token (`span.error_503` / `span.timeout` / `span.timeout_504`),
  a clean outcome must declare none of those.
- The bare `len(result["otel_signals"]) > 0` literal checks are gone; each
  scenario test now corroborates counts, routes and duration evidence
  (`/test/delay` span ≥ the injected 1.5s; 503 spans ≥ the semaphore's 3.0s
  acquisition timeout — the OTel instrumentation wraps the limiter, so the
  5xx span carries the wait).
- The tautology at old :149-150 (`assert result["success"] in (True, False)`)
  is deleted. The no-mutation staleness test now pins DATA-level facts: the DB
  holds exactly `cache_victim` (no `mutated_via_db` row) and the API serves
  that same name; the mutation test additionally asserts the DB really holds
  `mutated_via_db` while the API serves the stale cached name.
- Falsifiability guarantee (`TestCorroborationHelper`): a falsified result
  (claims 503 while the exporter holds only the real 200 from `/health`)
  raises `AssertionError`; the truthful-claim control passes. This is how the
  spec scenario "a falsified claim fails the suite" is verified — feeding the
  helper directly rather than corrupting a live scenario (settled decision).
- Negative tests gained exporter checks (recovery requests really served clean
  2xx, non-ERROR spans). Live scenario tests keep honest phrasing: the live app
  is a separate process with no shared exporter, so the real 504 and the
  pool-drain telemetry are the corroborating evidence there.

**Suite result:** 17 tests (15 scenario/control + 2 falsifiability). Green
against the live stack (17 passed) and inside the battery with the stack
stopped (15 passed, 2 live tests skipped cleanly by the `live_base_url`
preflight). Grep-verified: no `otel_signals`, no `in (True, False)`-class
assertion remains anywhere in `chaos/`.

## Task 3.1 — Corpus sync (M8 coupling)

`services/aiops-sentinel/aiops_sentinel/rag/index.py`: chunk body line
"Observed signals: " → "Declared signals: " (:257) and meta key `otel_signals`
→ `expected_signals` (:267). Extraction stays value-based — no change needed
there.

`services/aiops-sentinel/tests/test_rag.py`: `HARNESS_TWO_SCENARIOS` fixture
rewritten to the renamed real-harness shape (declared-signal dicts); the :399
assertion uses `expected_signals` and also checks the body says "Declared
signals: "; new guard test
`test_guard_real_harness_declared_signals_stay_in_sync` rebuilds the
chaos_signature docs from the REAL `chaos/harness.py` (via `_find_chaos_harness`,
the production resolution path) against a locked declaration map and fails on
drift in either direction — harness literals, extraction, the old meta key, or
observation-claim wording.

**Suite result:** `tests/test_rag.py` 30 passed; full `uv run pytest` from
`services/aiops-sentinel` **244 passed in 4.46s**.

## Task 4.1 — Full battery

Dev stack stopped first (`scripts/kill_sentinel_ops.sh`; ports 8001/8002/8003
free), then `uv run python scripts/run_all_tests.py`:

| Suite          | Result                          |
| -------------- | ------------------------------- |
| person-api     | 96 passed (46.3s)               |
| aiops-sentinel | 244 passed (4.7s)               |
| openwindow     | 100 passed (0.7s)               |
| chaos          | 15 passed, 2 skipped (36.7s)    |
| integration    | 16 passed (68.7s)               |

**5/5 suites passed in 157.2s, exit 0.** The 2 chaos skips are the gated live
scenario tests (stack intentionally down for the battery; they pass against a
live PostgreSQL-backed person-api). The integration suite spawns and tears down
its own stack — ports verified free afterwards.

`openspec validate sentinel-ops-v7`: **valid**. Two pre-existing warnings about
requirement-text length in the spec delta were left as-is (stylistic; the
change validates).

## Discrepancies and resolutions

1. **Cache-staleness heuristic false positive (harness quirk, kept).** The
   harness's `is_stale = cached_name == original_name` fires
   `cache.stale_read` on the no-mutation path too — an unchanged name cannot
   distinguish fresh from stale without a mutation to compare against, so the
   no-mutation path reports "staleness detected" for fresh data. Resolution:
   per D2/task 2.1 the harness logic stays untouched; the rewritten test pins
   the DATA-level fact (API response == database row, no mutation row exists)
   instead of asserting the heuristic's label as truth. Flagged here so the
   heuristic can be revisited in a future change if desired.
2. **Runner-test suite dicts need `description`.** Discovered while writing the
   task 1.1 tests (the header print dereferences `suite['description']`).
   Fixed in the test fixture; the runner's contract is unchanged.
3. **Falsified-claim scenario verified at the helper level.** The spec's
   "a falsified claim fails the suite" is exercised by feeding
   `assert_outcome_corroborated` a fabricated 503 claim against real 200-only
   telemetry (raises `AssertionError`), rather than by mutating a live
   scenario — settled decision, keeps the suite deterministic.
4. **`otel_signals` remnants are intentional.** Remaining references live only
   in openspec artifacts/archives (untouched), this log, and the guard test's
   negative assertions (`"otel_signals" not in chunk.meta`) that pin the old
   key from reappearing.

## Not done (by design)

- No `git commit`/`git push` — commits are user-owned.
- Change NOT archived — archive only on explicit operator instruction.