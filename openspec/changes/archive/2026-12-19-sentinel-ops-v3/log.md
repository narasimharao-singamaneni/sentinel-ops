# sentinel-ops-v3 — verification log

Task 4.3 record: full test-battery runs, the integration-failure forensics, and
the manual walkthrough of USER_GUIDE scenarios A–D on the dark Control Desk.
All harness log timestamps are UTC.

## 1. Full battery runs (`uv run python scripts/run_all_tests.py`)

### Run 1 — killed by environment, not by tests

Died at the outer shell output-capture cap (~33 KB; both run-1 and run-2
capture files are 32,995 / 32,994 bytes — the cap hides everything past
sentinel-99%). Machine contention inflated person-api to 990.8s wall (vs 46.4s
uncontended). Harness servers orphaned by the kill (start_new_session children
survive SIGTERM); killed by PID, ports 8001–8003 verified free.

### Run 2 — killed by environment, not by tests

Same capture cap. person-api ran fast (46.4s — proving run 1's 990.8s was
contention, not code). The integration phase burned ~84 minutes before the
outer timeout fired (exit 143) — a slow-LLM window; no test failure observed.
Harness servers orphaned again (PIDs 65812–65814, started 07:40:51 UTC, held
ports 8001–8003 with harness env); killed by PID. Their temp state dir
(`sentinel-e2e-state-pl_g_zdp`) and one test database survive as orphans.

Orphaned `openwindow_test_*` PostgreSQL databases (clean teardown drops the
DB; a killed run cannot): `openwindow_test_5a8a7fbfae82`,
`openwindow_test_6c5403972c71`, `openwindow_test_bf7adf32c314`. Dropping them
needs explicit approval — left in place, flagged in the final report.

### Run 3 — completed; 4/5 suites green, 1 integration failure (forensics below)

Redirected to `/tmp/sentinel-ops-fullrun.log` (no capture cap), 4h budget.
Completed on its own in **548.6s**:

| Suite | Result | Duration |
|---|---|---|
| person-api | ✅ 96 passed | 46.4s |
| aiops-sentinel | ✅ 243 passed | 4.8s |
| openwindow | ✅ 100 passed | 0.7s |
| chaos | ✅ 13 passed, 2 skipped | 36.9s |
| integration | ❌ 15 passed, **1 failed** | 459.8s |

Failed test: `integration/tests/test_e2e_db_timeout.py::test_db_timeout_504_produces_rca_incident_with_roi`
— "no real-LLM 504 incident within 300.0s".

Harness logs preserved: `integration/logs/{person-api,sentinel,openwindow}-1797087208.log`.

#### Forensics: the 504 incident was absorbed by the ingest guard (pre-existing flake, not a v3 regression)

Evidence chain (all from the preserved harness logs):

1. **The 504 fired and was reported.** person-api log: `sentinel_report` event,
   `status_code: 504`, `analyze_status: 200` (trace `45511d957b4d…`). Sentinel
   received the event and answered 200. The reporter's 30s timeout was not the
   issue; neither was delivery.
2. **Sentinel pushed it; openwindow's guard absorbed it.** openwindow log
   timeline: 14:53:29 incident **1** created (438-byte response = new row) by
   the approve test's first 503-flavor event; 14:55:08/14:55:10 the dashboard
   seeds created incidents 3 and 4 (1667/1555 bytes = new rows); **14:55:11 the
   504 event's ingest returned 281 bytes → `DUPLICATE_IGNORED`, id 1** (the
   duplicate-branch signature — every absorbed response in the run is exactly
   281 bytes).
3. **The guard's key** (`apps/openwindow/openwindow/incidents/views.py:55-80`):
   exact `(root_cause, target_resource)` match within a 10-minute cutoff →
   201 with the EXISTING id. The 504 event's LLM root_cause was therefore
   byte-identical to incident 1's, and incident 1 was 1m42s old — inside the
   window. The real event's raw_log/trace never got a row.
4. **The poll then failed correctly.** The test's poll skips incidents in
   `before_ids` and requires its own trace in `raw_log`; the absorbed id 1 is
   a pre-existing row carrying the approve event's evidence. 14:55:11 →
   15:00:32 is exactly the failed 300s budget (5m21s with overhead).
5. **Why the neighbouring tests passed.** The pool-exhaustion flood (15:00:53–57)
   was mostly absorbed into id 1 too — but one event's root_cause differed and
   created new incident **5** (1198 bytes), which carried the flood's trace, so
   its poll matched. The duplicate test passed because its assertions explicitly
   tolerate absorption (`test_e2e_duplicate.py:110-114`: "absorption → zero new
   rows"). The db-timeout test is the only one that *requires* its own row —
   absorption makes that unsatisfiable.

Root cause: greedy temperature-0 LLM degeneration emitted the same root_cause
string for two different evidence flavors (503 and 504) within the guard's
10-minute window. This is the exact absorption mechanism documented in
`e2e_helpers.py:62-75` — v2 fixed it for the dashboard *seed* by moving the
seed off the `person-api` namespace, but the approve test must run under
`person-api` (the reference stack remediates person-api only; a foreign
service fails build_dry_run and can never produce an approval row). A slower
suite ages the prior incident out of the window and passes; this run was fast
(1m42s gap), so the collision fired. Whether the degeneration repeats is a
coin flip — this run's own dashboard seeds got prose root-causes, so the
collapse is not fully deterministic.

Why not v3: the guard, the test, and the degeneration pattern are all v2-era.
v3 added `policy_mode`/`policy_reason` to the ingest body (views.py:92-98) —
fields the guard never reads — and `target_resource` = service-only is v2
behavior (test file line 34). No v3 change touches the collision.

### Run 4 — re-run of the unchanged battery: ✅ 5/5 green, exit 0

No code changed between runs 3 and 4 — the battery was re-run as-is.
Completed on its own in **740.8s** (`/tmp/sentinel-ops-fullrun2.log`):

| Suite | Result | Duration |
|---|---|---|
| person-api | ✅ 96 passed | 46.5s |
| aiops-sentinel | ✅ 243 passed | 4.8s |
| openwindow | ✅ 100 passed | 0.7s |
| chaos | ✅ 13 passed, 2 skipped | 619.5s wall (36.1s pytest) |
| integration | ✅ **16 passed** | 69.2s |

`test_db_timeout_504_produces_rca_incident_with_roi` **passed with no code
change** — the run-3 failure was the non-deterministic absorption coin flip,
exactly as diagnosed. Integration ran 69.2s vs run 3's 459.8s (no 300s failed
poll). Clean teardown verified: no stray processes, ports 8001–8003 free, no
new orphaned `openwindow_test_*` databases. Harness logs preserved:
`integration/logs/{person-api,sentinel,openwindow}-1797088765.log`.

Chaos timing note: 619.5s wall vs 36.1s pytest. The two skipped
`DbTimeoutLive` tests indicate a live-stack spawn attempt whose children
inherited the runner's stdout pipe and delayed EOF — consistent with the
known dead-timeout bug in `scripts/run_all_tests.py` (per-suite timeouts are
dead code; the stdout-EOF loop precedes `proc.wait(timeout)`). Pre-existing
v2-era behavior, no result impact, out of v3 scope — flagged, not fixed.

## 2. Manual walkthrough — USER_GUIDE scenarios A–D (dark Control Desk)

Run after run 4 went green, on the launcher stack (`scripts/launch_sentinel_ops.sh`:
person-api :8002, sentinel :8001, openwindow :8003). Dashboard checked live in
the browser panel at `http://127.0.0.1:8003/dashboard/`; API ground truth via
curl. All four scenarios verified against the guide's own expectations.

### Scenario A (§4) — real DB timeout ✅

- `curl "http://127.0.0.1:8002/test/db-delay?delay=5"` → **504** with body
  `database query timeout after 1.0s (pg_sleep 5.0s exceeded DB_QUERY_TIMEOUT)`
  and `x-request-id: 9e122098-d152-4fbe-ad98-b2b2d79c13ab`.
- New incident **8**: `target_resource` = `person-api` (service-only, no path
  suffix), `policy_mode` = MANUAL_REVIEW with the guide's example reason
  ("action 'manual_review' is not in the remediation whitelist"), confidence
  0.9, 2 verified chunk citations, honest `roi.agent_seconds` **4.17**.
- Trace verification: `grep <request-id> /tmp/sentinel-ops/person-api.log` →
  the record's `trace_id` `2795af23…ee0` (32 hex) appears in incident 8's
  `raw_log`, and the `sentinel_report` line (`analyze_status: 200`) carries
  the same trace.
- Nothing executed: approvals PENDING empty; executions shows only the
  pre-existing dev-DB row; no new operation.
- Dashboard rendering (expanded row 8's evidence drawer): **MANUAL REVIEW**
  badge + reason text, and the dry-run block reads **"no remediation payload
  — manual review"** — never a bare `{}` (template line 641–645).
- Control: `delay=0.3` → **200**, no incident. Pool sanity:
  `concurrency_in_use` **0** (no reservation leak).

### Scenario B (§5) — pool exhaustion ✅ with two guide-fidelity notes

- Worker created, 10 slot-holders (`delay=8`), then 12 concurrent lookups →
  **12/12 real 503s** (a complete wall), pool drained back to **0**.
- Coalescing: the two floods ran 36 reported events total; openwindow's guard
  absorbed identical `(root_cause, target_resource)` evidence down to **3
  incidents** (9, 10, 11) — massive coalescing, but not the guide's "expect
  one incident for the storm". Slightly different LLM root_cause strings fork
  rows; the guide's "one" is optimistic. **Flagged, not fixed** (guide edit
  needs approval).
- **Guide-fidelity note:** the guide says the dry-run action is "typically
  `reset_pool`" making B "the reliable input for scenario C". On this model
  all three floods proposed `manual_review` (one degenerate `...` fallback at
  conf 0.45) → zero approvals. The RCA prompt
  (`nodes.py:122`) gives the LLM freedom to choose manual_review whenever the
  evidence doesn't support a whitelisted action, and it exercised that
  freedom. The guide's escape hatch (§6) covers "everything landed on AUTO"
  but not "everything landed on MANUAL_REVIEW". **Flagged, not fixed.**
- Scenario C's input was obtained the way the tested E2E does it
  (`force_approval`, `e2e_helpers.py:157`): fresh reporter-shape 503 events
  POSTed to `/api/v1/analyze` until the graph pauses — **attempt 4** landed
  APPROVAL_REQUIRED (`reset_pool`, conf 0.82, thread
  `incident-0fd00a67a530bf23-6ed91118`, TTL 30 min). Attempts 1–3 were
  degenerate fallbacks, confirming the retry loop is load-bearing.

### Scenario C (§6) — decide an approval into execution ✅

- Pending queue (API + dashboard approval-queue section) shows the item with
  thread_id, `reset_pool` / HIGH RISK, confidence, RCA summary, verified
  chunk citation, frozen dry-run preview, `expires_at`.
- Decided **through the dashboard UI** (the guide's first option): Approve →
  note field ("manual walkthrough — sentinel-ops-v3 task 4.3 scenario C") →
  **Confirm approve** — posted via the same-origin decision proxy. The approval
  row records `approved_by: dashboard` with that note. (First Approve click
  opened the confirm step but the 10s queue re-render wiped it before the
  second click landed — a UI-refresh race worth noting, not a contract issue;
  the redo went through cleanly.)
- Execution evidence (deterministic, not log scraping):
  - executions: `att-98cee241…` — `SUCCEEDED`, `dry_run false`, `mode
    approved`, `attempt_no 1`, `action reset_pool`, `target person-api`,
    `duration_ms 5`, keyed to `op-d7c424ec…`.
  - operations: `op-d7c424ec…` — `SUCCEEDED`, `mode approval`,
    `attempt_count 1`, `approval_ref` = the thread; its `evidence` block
    carries the citations, trace id, and request id at decision time.
  - incident **12** flipped to **EXECUTED** (guarded status write) with honest
    roi: `approval_wait_seconds 82.78` (the real pending time),
    `agent_seconds 3.07`, `time_saved_minutes 94.15`,
    `writeback_status not_attempted` (pre-write-back status, v2's honest
    record).
- Idempotency: re-deciding the thread via `POST /api/v1/execute` → **200
  `ALREADY_DECIDED`**, still exactly **1** execution row, handler ran once
  (`result.reset_count: 1`).
- Dashboard reflection: "Executed." toast, queue "No pending approvals.",
  EXECUTED stat 1 → 2, TOTAL TIME SAVED +94.15 min, row 12 "Executed".
  (Decision-history drawer stays at 0 — legitimate: it proxies only
  REJECTED/EXPIRED/ACKNOWLEDGED; the execution landed in execution history.)

### Scenario D (§7) — stale-stamp backfill + idempotent resend ✅

- Analyze with a 6-hour-old event stamp (`2026-12-12T09:25:45Z`, guide's exact
  portable `python3 -c` one-liner) → 200 with the full response contract:
  `analysis_id`, `incident_id`, `policy_mode`, `recommended_action`,
  `confidence`, `citations`, `dry_run`, `approval` null, `execution` null,
  `degraded false`, and **`roi` on every path**:
  - `roi.agent_seconds` = **0.65** — the measured processing budget, not the
    ~6h gap a stamp-driven implementation would book (ceiling 600s).
  - `roi.time_saved_minutes` = **179.99** — positive and honest.
  - `writeback_status: ok` (terminal MANUAL_REVIEW wrote back inline).
- Identical resend → **new `analysis_id`**, **same `incident_id` (9)** —
  openwindow's 10-minute guard absorbed the ingest; dashboard incident count
  unchanged (12, max id 12): one incident, not two. (The first send also
  landed on the pre-existing incident 9 — its degenerate `...` root_cause
  collided with the flood's within the guard window — so the resend check ran
  against that stable id.)