# Implementation log — sentinel-ops-v8

Date: 2026-12-19. Scope: M9 poll trim + raw-log retention + the rate-limit
posture doc + the USER_GUIDE line-152 fix, per settled design decisions
D1–D4. All work is uncommitted on `main` alongside the v2–v7 remediation
delta (HEAD `8022fa7`) — commits are user-owned and were NOT made by the
agent. No monkeypatching anywhere: the command tests use `override_settings`
(the sanctioned settings seam) and real `call_command`; the Postgres parity
leg runs the REAL command against the harness's real Postgres-backed
openwindow.

## Task 1.1 — Light poll payload (M9 trim, D1)

- `openwindow/incidents/views.py`: `_incidents_payload` drops the
  `"raw_log"` key (comment records the split: evidence endpoint serves it on
  demand; the initial server-side render keeps it inline, one time).
  `dashboard_data` narrows its queryset with `.only(...)` over the settled
  light field list — `id, root_cause, confidence, status, target_resource,
  citations, dry_run_payload, roi, policy_mode, policy_reason, created_at`
  (`created_at` is required by `Meta.ordering ["-created_at"]`). The heavy
  column is never loaded for the poll. Verified the three queryset consumers
  are `.only()`-safe: `_counts` aggregates only (`.count()` /
  `.filter(status=...).count()`), `_incidents_payload` and
  `_total_time_saved` read only listed fields — no deferred-field N+1.
- Untouched deliberately: the ingest response (views.py's ingest branch
  keeps `raw_log`), `_incident_row.html` (first paint keeps the log inline),
  and the `dashboard` server render (full queryset).
- Dev-DB walkthrough check (stack running): `/dashboard/data/` rows carry
  the 11 light keys and ZERO rows carry `raw_log`; counts `{total: 22, new:
  17, executed: 5, duplicate: 4}` and totals unchanged from v6's shape.

## Task 2.1 — On-demand raw log (M9 trim, D1)

- `views.py`: new `dashboard_incident_raw_log(request, pk)` — `require_GET`,
  404 on unknown id (`{"detail": "Incident not found"}`, the file's
  established shape), else `JsonResponse({"raw_log": incident.raw_log})` —
  `null` when the log is absent or pruned. The docstring records the honest
  empty state: the DB cannot distinguish pruned from never-present (both
  NULL) and the renderer makes no claim about which.
- `urls.py`: route `dashboard/incidents/<int:pk>/raw-log/` in the Dashboard
  block, after `dashboard/data/`.
- `dashboard.html` JS: `rowHtml` drops the `inc.raw_log` read — evidence
  details now render an empty `<div class="raw-log-slot">` instead of a
  `<pre class="raw-log">`. New lazy-fetch machinery: `rawLogCache` (per
  incident id, stores null results too), `rawLogPending` (in-flight
  dedupe), `fillRawLog(id)` (fetch → cache → fill; a failed fetch caches
  nothing and retries on next open — the poll's keep-last-known-state
  posture), `rawLogSlotFor(id)` (re-finds the row by `data-id` at fill time
  — a poll re-render may have replaced the DOM mid-flight), and a delegated
  `toggle` listener registered with `capture: true` (toggle does not bubble)
  scoped to `details.citations` inside `.incident-row` — the approval queue's
  evidence details are untouched. Null fills nothing: honest empty state,
  never "undefined".
- Tests: `TestIncidentRawLogEndpoint` (test_data_endpoint.py) — returns the
  seeded log, 404 unknown, POST rejected (405 via the test client; against
  the live server the CSRF middleware answers 403 first — same as every
  other non-exempt route, and both are "rejected"), null for both a pruned
  row (backdated via `.update(raw_log=None)`, `created_at` is `auto_now_add`)
  and a never-present row, with both incidents remaining fully queryable on
  the poll wire. `test_evidence_details_fetch_raw_log_on_open`
  (test_dashboard.py) asserts the toggle wiring on the rendered page — the
  house pattern for JS behavior (no browser-level infrastructure exists).

## Task 2.2 — Payload-shape tests rewritten (split contract)

- `test_data_endpoint.py`: the field-list test drops `raw_log` from the
  required fields, asserts NO row carries the key, and adds the split
  contract's other half — the trimmed field stays reachable through the
  evidence endpoint (asserted against the seeded DB-timeout row).
- `test_dashboard.py::test_payload_keys_match_template_accessors`: the
  light key set is asserted on the wire, `raw_log` absence asserted, and
  `raw_log` verified through the evidence endpoint. The docstring records
  that the old "server paint and JS poll renderer read the same keys"
  contract is DELIBERATELY superseded (the server render keeps raw_log
  inline, one time; `_incident_row.html` untouched).
- Verify: `uv run pytest tests/ -q` from apps/openwindow — **138 passed**
  (baseline 126 + 12 new: 4 endpoint tests, 1 toggle-wiring test, 7 command
  tests).

## Task 3.1 — Raw-log retention (M9 retention, D2)

- `django_settings.py`: `RAW_LOG_RETENTION_DAYS` from
  `OPENWINDOW_RAW_LOG_RETENTION_DAYS`, read at import like every other
  env-backed setting (house pattern); unset → `None`; a malformed value
  fails loudly at settings import (ValueError) rather than silently
  disabling retention.
- New command package `openwindow/incidents/management/commands/` (first
  management command in the repo) with `prune_raw_logs.py`: `--days`
  optional int; default from the setting; unset + no flag → "retention not
  configured" and exit 0 (inert — pruning destroys evidence, so it is
  ALWAYS explicit operator intent); else a single
  `.filter(created_at__lt=cutoff, raw_log__isnull=False).update(raw_log=None)`
  — engine-agnostic, and the `isnull=False` guard keeps the count honest
  (never phantom hits). Prints the pruned count. NULL, not deletion:
  incidents, citations, dry-run payloads, and policy fields are the
  operational record and never expire.
- Unit tests (`tests/test_prune_raw_logs.py`, SQLite + `override_settings`):
  eligible old rows pruned while EVERY other field survives; non-eligible
  (fresh/recent) untouched; inert when unconfigured; the knob stands in for
  the flag and the flag wins when both are present; idempotent re-run;
  null rows not counted; `--days 0` prunes everything log-bearing.
- Postgres parity leg (`integration/tests/test_e2e_raw_log_retention.py`,
  v6 precedent — engine-divergence checks run against the harness's
  Postgres-backed openwindow): the narrowed `.only(...)` queryset serves the
  light key set on Postgres (no `raw_log` key, every light key present) and
  the evidence endpoint serves the log on demand; then the REAL
  `manage.py prune_raw_logs` subprocess (the conftest's `run_migrations`
  invocation shape, against the session's temp DB) proves knob-default,
  inert-with-no-knob (exit 0, honest report, nothing pruned), `--days 0`
  prune, idempotent re-run, and post-prune survival — incident intact,
  evidence endpoint answers the honest null, poll row fully queryable. The
  probe row carries a uuid marker (cannot collide with any other test's
  guard identity).

## Task 4.1 — README posture notes (D2/D3)

- `apps/openwindow/README.md`:
  - Endpoint table: `/dashboard/data/` row notes the light rows (raw_log not
    on this wire); new row for `GET /dashboard/incidents/<id>/raw-log/`.
  - New "Raw-log retention (opt-in)" subsection under the incident model:
    the command, its usage, off-by-default + explicit-intent posture, the
    inert behavior, cron/launchd wrapper as the ONLY automation story, and
    the honest empty state after pruning.
  - New "Ingest surface posture (throttling trigger)" subsection after the
    Incident API table (D3): unthrottled BY DESIGN on a loopback
    single-operator stack; v4's control token gates WHO may post,
    throttling would gate HOW FAST; the trigger is ANY bind beyond loopback
    (reverse proxy, container port exposure, multi-host) — add request
    throttling BEFORE exposure. The absence is the documented posture, not
    an oversight.
  - Configuration table: `OPENWINDOW_RAW_LOG_RETENTION_DAYS` row (default
    unset → command inert; malformed value fails at settings import).

## Task 4.2 — USER_GUIDE line 152

- The overpromise ``person-api:/api/v1/active/workers/<worker-id>``
  replaced with `person-api` plus the line-98-style clarification (ingest
  posts the service as `target_resource` — no path suffix; the request path
  feeds the endpoint fingerprint, not the target). Line 152 and line 98 now
  make the SAME format claim. Grep verify: no `person-api:/` path-suffix
  claim remains in the guide. The guide's other raw_log mention (line 111)
  is a grep-path claim against the person-api log file, not a poll field —
  untouched, as the task text predicted.

## Forced adaptation — integration e2e consumers (see Discrepancies 1)

design.md:15 claims "Integration tests poll `/dashboard/data/` for id/roi/
status only — unaffected". That is factually wrong: THREE integration test
files read `raw_log` off the poll payload and would fail the moment task
1.1 dropped the key. Task 5.1's battery-green requirement forces the
adaptation:

- `e2e_helpers.py`: new `incident_raw_log(ow, incident_id)` (fetches one
  incident's raw log from the evidence endpoint; asserts 200, returns the
  value or None). `incidents_matching` is now ASYNC and takes the `ow`
  client first: it fetches each target-matching candidate's raw log through
  the evidence endpoint and ATTACHES `raw_log` to the matched dicts — so
  every caller's `inc["raw_log"]` read and the marker-match semantics are
  preserved exactly.
- `test_e2e_pool_exhaustion.py`: `_poll_for_incident` awaits the new
  `incidents_matching(ow, ...)`; the control loop fetches each incident's
  log via `incident_raw_log` (cached per id within each round) instead of
  reading `inc.get("raw_log")`. All assertions unchanged.
- `test_e2e_db_timeout.py`: same treatment for `_poll_for_db_timeout_incident`
  and its control loop. The test body's `raw = incident["raw_log"]` read
  still works — the matched dict carries the attached log.
- `test_e2e_duplicate.py`: the new-row evidence check fetches the row's raw
  log from the evidence endpoint (its sole wire path after ingest).
  Assertions unchanged.
- Sentinel's own raw_log consumers (`services/aiops-sentinel/.../rag/index.py`
  and `tools/handlers.py`) read `raw_log` from `/dashboard/data/` via
  `.get(...) or ""` — they degrade silently (empty string), never crash, and
  their fakes keep the Sentinel suite green. NOT modified (out of scope);
  flagged in Discrepancies 3.

## Task 5.1 — Full battery + manual walkthrough

Battery run 2 under `caffeinate -is` (sleep produced wall-clock artifacts
in v4/v6), `uv run python scripts/run_all_tests.py` from repo root, dev
stack stopped, log redirected (`v8-battery-2.log`):

| Suite          | Result                          |
| -------------- | ------------------------------- |
| person-api     | 113 passed (46.2s)              |
| aiops-sentinel | 271 passed (4.3s)               |
| openwindow     | 138 passed (0.3s)               |
| chaos          | 15 passed, 2 skipped (36.1s)    |
| integration    | 21 passed (70.2s)               |

**5/5 suites passed in 159.7s, exit 0.** The 2 chaos skips are the gated
live-scenario tests (stack intentionally down for the battery). The
integration suite spawned and tore down its own stack; it now runs 21 tests
(baseline 20 + the new Postgres parity leg, PASSED by name). Run 1 failed
only on the parity leg's own test value (Discrepancy 6 — fixed before this
run); no flakes required a retry on this run (the known LLM-citation and
latency-timeout flakes did not appear).

Manual walkthrough (stack via `scripts/launch_sentinel_ops.sh`, torn down
after):

1. **Poll trim** — `GET /dashboard/data/`: 22 rows, ZERO carrying `raw_log`;
   light keys exactly the 11 settled fields; counts/totals unchanged
   (`{total: 22, new: 17, executed: 5, duplicate: 4}`, saved 2269.68).
2. **Evidence endpoint** — per-incident `GET
   /dashboard/incidents/<id>/raw-log/`: live logs for seeded incidents,
   `{"raw_log": null}` for a log-less one; 404 on unknown id; POST rejected
   (403 via CSRF middleware on the live server — matching every other
   non-exempt route; the unit test's 405 is the test-client view). The
   served dashboard page carries the toggle wiring (capture-phase toggle
   listener, `details.citations` scope, evidence-URL construction,
   `raw-log-slot`, `rawLogCache`) — verified against the live page; no
   browser-level infrastructure exists (the established static-assertion
   pattern covers the wiring in CI).
3. **Retention** — seeded a walkthrough probe incident (id 23, marker raw
   log), backdated it 40 days via `.update(created_at=...)`, ran
   `prune_raw_logs --days 0`: "pruned raw_log from 22 incident(s)" — the
   22 log-bearing dev rows NULLed, EXPECTED semantics (do-not-work-around
   per the session's ground rules; the probe plus 21 dev rows). Probe
   verified after: incident 23 INTACT (NEW, root_cause and target intact),
   `raw_log = None`, evidence endpoint answers `{"raw_log": null}`, poll row
   fully queryable without a raw_log key. Inert run (no flag, no knob):
   "retention not configured — ... (nothing pruned)".
4. Teardown: `scripts/kill_sentinel_ops.sh` (ports 8001–8003 free); the
   battery then spawned and tore down its own stack.

`openspec validate sentinel-ops-v8`: **valid**, with exactly the two expected
>500-char length WARNINGs (ADDED "Raw-log retention", MODIFIED "Dashboard
data endpoint") and nothing else — the predicted baseline, matched exactly.

## Discrepancies and resolutions

1. **design.md:15's "unaffected" claim is wrong — integration consumers
   adapted (FORCED).** The design says integration tests poll
   `/dashboard/data/` "for id/roi/status only". Three files actually read
   `raw_log` off the poll payload (`test_e2e_pool_exhaustion.py` poll +
   control loop, `test_e2e_db_timeout.py` poll + control loop,
   `test_e2e_duplicate.py` new-row evidence). Once task 1.1 drops the key,
   `inc["raw_log"]` raises KeyError. Task 5.1 requires the battery green,
   so the adaptation is not optional: reads migrated to
   `GET /dashboard/incidents/<pk>/raw-log/` via the new helper, ALL
   assertions preserved. The helper design (attach raw_log to matched dicts)
   keeps the callers' evidence reads byte-identical to before the wire
   split.
2. **Line anchors in tasks.md drifted.** The task text names
   `test_data_endpoint.py:79` and `test_dashboard.py:428`; current positions
   were :80 and :473 (found by grep). Anchored by content, not line number.
3. **Sentinel's raw_log consumers degrade silently — flagged, not changed.**
   `services/aiops-sentinel/aiops_sentinel/rag/index.py:302` and
   `tools/handlers.py:194-198` read `raw_log` from `/dashboard/data/` via
   `.get(...) or ""`: after the trim they get `""` — no crash, but the
   RAG index and the tool handler lose the evidence text they used to read.
   The Sentinel suite stays green (its fakes carry raw_log; nothing asserts
   the poll wire). Out of v8's scope (design D-scope: apps/openwindow +
   guide); flagged here and in the final report as a follow-up candidate —
   the fix would be pointing those reads at the evidence endpoint.
4. **POST rejection differs by client.** The unit test asserts 405
   (require_GET via the test client, which bypasses CSRF); the live server
   answers 403 (CsrfViewMiddleware runs before method dispatch) — the same
   behavior as every other non-exempt GET-only route (`/dashboard/data/`
   included, verified live). Both are "POST rejected"; recorded so the two
   numbers don't read as a contradiction.
5. **`--days 0` NULLed all 22 log-bearing dev rows in the walkthrough.**
   Expected semantics per the session's ground rules (dev-DB rows stay; the
   walkthrough's prune NULLs their raw logs). No workaround applied; the
   probe incident's survival-plus-null was the actual assertion target and
   it passed.
6. **Battery run 1 failed on the parity leg's own test value — fixed, re-run.**
   Run 1: 4/5 suites green; `test_e2e_raw_log_retention.py` failed with
   `OverflowError: date value out of range` — the leg's knob probe used
   `OPENWINDOW_RAW_LOG_RETENTION_DAYS=999999`, and
   `timezone.now() - timedelta(days=999999)` underflows the datetime range.
   A TEST bug, not a command bug: the command takes operator intent as
   given (an absurd window is misuse; no validation added — tasks.md and
   the spec name none). The leg now probes with `36500` (~100 years —
   still proves the knob was read and nothing pruned; range-safe). Battery
   re-run under `caffeinate -is` with the same log-redirect discipline.

## Not done (by design)

- No `git commit`/`git push` — commits are user-owned.
- Change NOT archived — archive only on explicit operator instruction.
- `services/aiops-sentinel` untouched (Discrepancy 3 flags its poll-wire
  reads as a follow-up candidate).
- No throttling implementation — D3's trigger (any bind beyond loopback)
  has not fired; the README documents the posture and the trigger.
- Deferred items untouched per design D-Deferred: `_counts` query
  consolidation, delta polling, automatic retention scheduling (automation
  is the documented cron/launchd wrapper only).
- Known flakes not fixed (out of scope): local-LLM citation fidelity,
  real-LLM latency vs e2e timeouts.