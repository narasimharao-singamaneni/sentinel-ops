# Implementation log — sentinel-ops-v6

Date: 2026-12-19. Scope: M4 (dead statuses + duplicates KPI) + M5 (ingest
length validation) + M9's dedup race, per settled design decisions D1–D5.
All work is uncommitted on `main` alongside the v2–v8 remediation delta
(HEAD `8022fa7`) — commits are user-owned and were NOT made by the agent.
No monkeypatching anywhere: the concurrency test uses real threads against
real Django views; the Postgres legs run against real Postgres.

## Task 1.1 — Dead-path deletion (M4, D1)

- `openwindow/incidents/models.py`: `Incident.Status` trimmed to `NEW` +
  `EXECUTED`, with a docstring recording why the other two left the
  vocabulary (decisions live on Sentinel's approval row; suppressed
  duplicates are ledger rows, never incident states).
- `openwindow/incidents/views.py`: the unreachable 409 guard in
  `update_incident_status` deleted with its `DUPLICATE_IGNORED` branch;
  the `NEW | APPROVED -> EXECUTED` comments rewritten to the single legal
  transition; the module header comment above the dead v1 approve view
  updated (its "optimistic APPROVED-first transition" note now says the
  transition died with the status).
- `dashboard.html`: the dead `.status-APPROVED` / `.status-DUPLICATE_IGNORED`
  badge rules, the `STATUS_LABELS` entries, the `tabMatch` pending/history
  branches (pending is `NEW`-only now; history is `EXECUTED`-only), the
  `.kpi-approved` spark rule, the Approved KPI chip markup, and the
  approved chip's `seedSparks` / poll `setChip`+`pushSample` wiring all
  removed. **Kept deliberately:** `.status-AUTO_APPROVED`, the `--approved`
  CSS variable, and the decision-history comments — those are Sentinel's
  APPROVAL/OPERATION badge vocabulary, not the incident enum.
- `README.md`: the two dead status rows replaced by the two real statuses
  plus a paragraph naming the ledger and the new index; the "What it does"
  bullet now states the 10-minute window and the ledger.
- Read-only dev-DB check BEFORE the choices migration (via
  `manage.py shell`): `Incident.objects.filter(status__in=["APPROVED",
  "DUPLICATE_IGNORED"]).count()` = **0** (21 rows: 16 NEW + 5 EXECUTED) —
  the dashboard-truthfulness claim confirmed against the live dev
  database. Choices carry no DB constraint, so no data migration exists.
- Verify: `grep -rn "APPROVED\|DUPLICATE_IGNORED" apps/openwindow` (minus
  migrations) shows only comments documenting the deletion; `AUTO_APPROVED`
  hits are all Sentinel-vocabulary and stay. `uv run pytest tests/ -q`:
  **126 passed**.

## Task 2.1 — DuplicateHit ledger (M4, D2)

- `models.py`: `DuplicateHit(incident FK → Incident, CASCADE,
  related_name="duplicate_hits", created_at auto_now_add)` — append-only,
  one row per absorption, `ordering = ["-created_at"]`. Docstring records
  the two rejected alternatives (no marker Incident rows — a marker would
  hijack the dedup guard's own SELECT and chain later duplicates into it;
  no incident deletion exists in scope, so CASCADE's referent-loss case is
  the only one the design acknowledged).
- Migration `0005_v6_dead_statuses_duplicatehit_dedup_index.py` — ONE
  migration per the design's Migration Plan: enum choices trim + table
  creation + index swap (3.2's). No data change (verified: no row can hold
  a removed status).

## Task 2.2 — Duplicate branch rewire + duplicates KPI (M4, D2)

- `views.py` duplicate branch: appends `DuplicateHit` inside the atomic
  block before responding; the response keeps `id`, `created_at`,
  `duplicate: true` and every existing field, and drops ONLY the phantom
  `"status": "DUPLICATE_IGNORED"` literal. `_counts` now serves
  `duplicate` as `DuplicateHit.objects.count()` and drops the `approved`
  key entirely — every chip counts something a real writer produces.
- `dashboard.html`: KPI chips render total / new / executed / duplicates
  (ledger) / saved — no permanently-zero chip remains.
- Tests: `test_ingest.py`'s duplicate test rewritten against the ledger
  (phantom-status assert replaced by `"status" not in body` + one ledger
  row + unchanged incident count); `test_dashboard.py`'s two fabricating
  tests (`APPROVED -> EXECUTED`, the 409 refusal) deleted with the code
  they fabricated for, replaced by `test_counts_duplicate_reflects_the_ledger`
  (two absorptions show duplicates 2, incident count unchanged, wire payload
  drops `approved`); `test_two_absorptions_show_duplicates_two` pins the
  spec's "two absorptions show 2" end-to-end through `/dashboard/data/`.
  The zero-counts, data-endpoint, dark-theme spark-list, and integration
  live-stack shape assertions were updated to the v6 chip set (see
  Discrepancies 1–2).

## Task 3.1 — Ingest length validation (M5, D4)

- `views.py`: over-length `target_resource` (255) or `policy_mode` (20) →
  400 naming the field, limits read from `Incident._meta.get_field(...)`
  — view and schema cannot diverge. `policy_mode` stays length-only (raw
  value passthrough preserved); `root_cause` stays unbounded (D5). The
  check runs before any DB write, so on Postgres the schema limit can never
  raise an unhandled truncation error at INSERT (a 500).
- Tests: `TestIngestLengthValidation` — 256-char target_resource → 400
  naming the field, 21-char policy_mode → 400 naming the field, both with
  zero rows written; at-limit values (255 / 20) ingest, the at-limit
  policy_mode being an UNKNOWN value (length-only proof).
- Postgres leg: the unit suite runs on SQLite, which does not enforce
  varchar limits — so the design's "both engines" clause (testing strategy:
  "the suite's Postgres harness makes divergent-500 regressions
  detectable") needed real Postgres coverage. Added
  `integration/tests/test_e2e_ingest_validation.py`: direct POSTs to the
  harness's Postgres-backed openwindow ingest (the S2S route — csrf-exempt,
  untokened, no LLM involved). Both over-length cases assert 400 (never
  500) and no row written. **All three pass on the battery's Postgres run.**

## Task 3.2 — Dedup index reshape (M9, D5)

- Migration drops `idx_inc_dedup` `(root_cause, target_resource)`; adds
  `idx_inc_target_created` `(target_resource, created_at)`. `root_cause`
  stays an unbounded TextField with NO btree entry over it — the dedup
  query narrows by target + window through the new index, then compares
  `root_cause` by equality over the (few) matching rows, so Postgres's
  ~2,704-byte btree value limit cannot be hit.
- Unit: `test_long_root_cause_ingests_and_dedups` — a ~7 KB root_cause
  ingests and the guard still resolves the match.
- Postgres leg: the new integration file's third test ingests an ~9 KB
  root_cause on the harness's Postgres (201, `duplicate` false), then the
  identical payload again (absorbed — `duplicate` true, same id, no status
  key), proving both the index swap and the equality-based dedup on the
  engine where the old index could fail. **Passes on the battery run.**

## Task 3.3 — Atomic dedup guard (M9, D3)

- `views.py`: the check-and-create runs inside `transaction.atomic()` under
  a module-level `threading.Lock` (`_INGEST_LOCK`). The lock spans LOCAL DB
  WORK ONLY — the header comment records that the ingest path makes zero
  HTTP/external calls and that any collaborator adding one must move it
  outside the lock. The multi-worker trigger (gunicorn/uwsgi pool → Postgres
  advisory xact lock keyed on a hash of the guard identity) stays documented
  in design D3, untouched.
- Test: `TestIngestConcurrency::test_concurrent_identical_ingests_yield_one_incident`
  — 8 real threads post the identical payload through real Django views
  behind a `threading.Barrier`; asserts exactly one creator, 7 absorptions,
  one incident id across all responses, exactly one incident row, and 7
  ledger hits. `transaction=True`: worker threads commit on their own
  connections outside the per-test rollback (the shared-cache in-memory
  SQLite test DB is shared across threads), so the suite flushes after the
  test instead — nothing leaks into later tests.

## Task 4.1 — Full battery + manual walkthrough

Battery run 1 failed one integration test (`test_live_stack.py` still
asserted the old counts shape including `approved` — a direct consequence of
the M4 rewire, updated to the v6 shape with an explicit "approved gone"
assert). Battery run 2 under `caffeinate -is` (sleep produced wall-clock
artifacts in v4), `uv run python scripts/run_all_tests.py` from repo root,
dev stack stopped:

| Suite          | Result                         |
| -------------- | ------------------------------ |
| person-api     | 113 passed (46.2s)             |
| aiops-sentinel | 271 passed (4.4s)              |
| openwindow     | 126 passed (0.3s)              |
| chaos          | 15 passed, 2 skipped (36.1s)   |
| integration    | 20 passed (65.5s)              |

**5/5 suites passed in 155.2s, exit 0.** The 2 chaos skips are the gated
live-scenario tests (stack intentionally down for the battery). The
integration suite spawned and tore down its own stack; ports verified free.
No flakes required a retry on this run (the known LLM-citation and
latency-timeout flakes did not appear).

Manual walkthrough (stack via `scripts/launch_sentinel_ops.sh`; migration
0005 applied to the dev DB at launch):

1. **Storm** — 5 identical POSTs to `POST /api/v1/incidents` (unique uuid
   evidence) against the live stack: all 201; **1 creator**
   (`duplicate: false`, `status: NEW`) + **4 absorptions** (`duplicate:
   true`, the same id, NO status key — keys are exactly confidence,
   created_at, duplicate, id, message, root_cause, target_resource).
2. **KPIs** — `GET /dashboard/data/`: counts `{total: 22, new: 17,
   executed: 5, duplicate: 4}` — `duplicate` is the LEDGER count (4
   absorptions) while exactly 1 incident row exists for the evidence; no
   `approved` key. The rendered page carries `chip-duplicate` and no
   `chip-approved`.
3. **Long-root_cause Postgres ingest** — the dev openwindow runs on SQLite,
   so the Postgres leg ran against a fresh ephemeral database
   (`openwindow_walkthrough_v6`, migrations applied, a second openwindow on
   :8004 with the launcher's own env): an **11,520-char (~11 KB)
   root_cause** ingested 201 `duplicate: false` / `status: NEW` — no btree
   value-size failure — and the identical payload was absorbed (201,
   `duplicate: true`, same id, no status key); counts `{total: 1, new: 1,
   duplicate: 1}`.
4. Teardown: the :8004 server killed by its tracked PID (port verified
   free), the ephemeral database dropped, the stack stopped via
   `scripts/kill_sentinel_ops.sh` (ports 8001–8003 free).

Note: the storm left its 1 incident + 4 ledger rows in the dev SQLite DB —
inherent to "storm the ingest endpoint" against the dev stack; they are
harmless NEW/ledger rows (removing them would be destructive SQL, not run).

`openspec validate sentinel-ops-v6`: **valid**, with exactly the baseline
findings — three >500-char length WARNINGs (Duplicate-hit ledger ADDED,
Ingest response contract MODIFIED, Summary counts MODIFIED) and ONE INFO
(Dark Control Desk theme not found — v6's delta stacks on v3's unarchived
change). Nothing else flagged; the stacking state was left as-is per the
workflow follow-up.

## Discrepancies and resolutions

1. **The grep verify forced cleanup beyond the named spots.** tasks.md 1.1
   names the 409 guard, the comments, the pending-tab branch, and the README
   row — but "grep shows no reference to either removed status outside
   migrations" also caught the dashboard's `.status-APPROVED` /
   `.status-DUPLICATE_IGNORED` CSS rules, the `STATUS_LABELS` entries, the
   `tabMatch` history branch, the `.kpi-approved` spark rule, and the
   approved chip's seed/poll wiring. All removed (each is a reference to a
   deleted status). `AUTO_APPROVED` — a DIFFERENT, Sentinel-vocabulary token
   — was checked hit-by-hit and kept where it belongs.
2. **More tests asserted the old shape than tasks.md named.** The task text
   named `test_dashboard.py:509, :529`; the shape change also broke the
   zero-counts test, `test_data_endpoint.py`'s counts dict, the dark-theme
   spark-list test (`spark-approved`), and integration's
   `test_live_stack.py` counts keys. All updated to the v6 shape — each was
   asserting a chip key the M4 rewire deleted, so none could survive as-is.
3. **"The suite's Postgres run" (tasks 3.1/3.2) vs the unit suite's engine.**
   The unit suite runs on SQLite (pytest-django's shared-cache in-memory
   DB; no `DJANGO_DB_URL` anywhere in its config). Resolution: unit tests
   prove the contract where SQLite's non-enforcement makes a missing
   validation detectable (silent 201 instead of 400), and the design's
   "both engines" clause is honored by the new Postgres-backed integration
   tests + the walkthrough's Postgres leg.
4. **Concurrency test isolation.** Worker threads commit outside the
   per-test transaction rollback; `transaction=True` (flush-after) is the
   pytest-django-sanctioned pattern for threads, documented in the test's
   docstring.
5. **Stale docstring left in place.** `integration/tests/test_e2e_duplicate.py`'s
   module docstring still says "the DUPLICATE_IGNORED ride 201 with the
   existing id" — prose only; the test's assertions (id equality +
   out-of-band row counts) are unaffected and the file is untouched. Noted
   here rather than edited, since the task list never named it.

## Not done (by design)

- No `git commit`/`git push` — commits are user-owned.
- Change NOT archived — archive only on explicit operator instruction, after v3.
- v8's openwindow work (raw_log trim, lazy raw-log fetch, retention pruning,
  rate-limit note, USER_GUIDE flag) untouched; v4's CSRF/token/identifier
  work not redone.
- No data migration — the choices trim is choices-only (0 dev rows held a
  removed status, verified pre-migration).
- Sentinel-service status vocabulary (`services/aiops-sentinel` rag/index.py
  and nodes.py comments) out of scope; the reporter only reads `data["id"]`
  from the ingest 201 response, so dropping the phantom status is safe
  cross-service.