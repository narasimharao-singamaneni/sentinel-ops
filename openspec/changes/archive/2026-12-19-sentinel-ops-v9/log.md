# Implementation log — sentinel-ops-v9

Date: 2026-12-19. Scope: the triage-first sweep of the 33 review Minors plus
the raw_log consumer gap, per the settled design decisions D1–D5 and the
user-locked scope in `triage.md`. All work is uncommitted on `main` alongside
the v2–v8 remediation delta (HEAD `8022fa7`) — commits are user-owned and were
NOT made by the agent.

## Triage gate (tasks 1.1–1.3) — the commitment document

- All 33 Minors re-verified against the CURRENT tree, not the review's
  snapshots; `triage.md` records disposition + current file:line + evidence per
  finding. Two pre-triage scan predictions were corrected by re-verification:
  m26 is ALIVE (the initial grep searched the wrong package dir) and m29 is
  DEAD (the README dedup-index claim is already accurate in the current tree —
  struck, no fix).
- Scope locked by user decision: Sentinel fault-reachable set m5, m8, m9, m12,
  m15, m16 · openwindow m19, m20, m21-lock, m26 + doc-truth m23/m24/m25 ·
  scripts m30, m32, m33 · the raw_log gap — 17 items incl. the gap. 16
  won't-fix records with reasons; m4/m6/m7/m11 deferred; ingest rate limiting,
  citation-fidelity flake policy, FAILED-ops dashboard tension, timeout
  layering, and MCP tokenization deferred WITH triggers.
- The raw_log consumer gap verified end-to-end: `rag/index.py` and
  `handlers.py` read sites confirmed; the v8 evidence endpoint contract (200
  `{"raw_log": <text|null>}`, 404 `{"detail": "Incident not found"}`) matches
  the delta.

## Group 2 — Sentinel raw_log consumers (tasks 2.1–2.3, rca-pipeline delta)

- Shared helper `_fetch_raw_log(client, openwindow_url, incident_id)` in
  `handlers.py` — the single degradation policy for both consumers: returns
  `""` for pruned/null, 404, unreachable, and malformed bodies; NEVER raises.
  A dead endpoint degrades excerpts, never the call.
- Incident-resolution corpus source (2.1) and `get_trace_context` (2.2) both
  point at `GET /dashboard/incidents/{id}/raw-log/`; logs fetched CONCURRENTLY
  per incident (`asyncio.gather`) so the fan-out costs one round-trip of wall
  time. Degraded incidents ride the `"Raw log excerpt: unavailable"` marker
  line — never fabricated — and still contribute to the corpus.
- Tests (2.3): live-log excerpt parity with pre-v8 behavior (fetch path,
  400-char cap pinned); pruned/404/unreachable mark without fabricating (fetch
  level + build level — reindex stays `sources_failed == []`); unreachable
  endpoint does not fail reindex or the tool call (warning logged).

## Group 3 — Sentinel robustness (tasks 3.1–3.7, fault-reachable set)

- m5 (3.1): `parse_utc` tzinfo guard in `store/db.py` — naive ISO timestamps
  normalize to UTC (the documented storage convention, never a guess); one
  naive timestamp can no longer TypeError the whole telemetry tool call.
- m8 (3.2): the telemetry verdict except in `tools/handlers.py` split —
  httpx.HTTPError → "unreachable" (logged); KeyError/TypeError/ValueError →
  "payload unusable (FaultType)" (logged). The swallowed exception is now
  visible in the log.
- m9 (3.3): `asyncio.gather(..., return_exceptions=True)` on the telemetry
  fan-out — a failed leg cannot orphan its sibling request; both legs awaited,
  first failed leg re-raised into the existing ToolError wrapper (contract
  message unchanged).
- m12 (3.4): RAG write phase guarded in `build_rag_index` — per-source
  try/rollback: a write fault degrades like a read fault (rows kept, source
  reported failed, never raises); the reindex endpoint keeps its "degraded
  corpus is never a 5xx" promise; endpoint + CLI inherit.
- m15 (3.5): `env_file` and the default `STATE_DB_PATH` anchored to the
  SERVICE root (`services/aiops-sentinel/`), not the repo root — a repo-root
  anchor would silently relocate the existing dev DB
  (`services/aiops-sentinel/state/sentinel.sqlite`), an unapproved side
  effect. Service root gives the same CWD-independence with the DB staying
  put; relative env overrides resolve against it, absolute values pass
  through.
- m16 (3.6): `_incident_fp` identity is now JSON-encoded (quoted,
  length-typed) — no delimiter left to collide; the salt is kept.
- Tests (3.7): 10 new — parse_utc×2, naive-in-window, fp-collision,
  one-leg-gather, payload-vs-unreachable×2, status-fault logging,
  service-root default, relative-override anchoring, write-fault degradation.

## Group 4 — Openwindow hardening (tasks 4.1–4.5)

### m19 — guarded `resp.json()` on 200 responses (4.1)

- Shared `_safe_json(resp)` helper: `try resp.json() except ValueError → None`
  (ValueError covers httpx JSONDecodeError + bad-UTF-8), non-dict → None.
- Wired at all four former unguarded sites: `_proxy_get` feeds → the existing
  502 `{"unavailable": True}` mapping; execute/acknowledge/`_post_operation`
  → `{ok: False, status: "MALFORMED", message: ...}` envelopes — the dashboard
  JS reads only `ok`/`message`, so the honest "outcome unproven / NOT
  confirmed / unconfirmed" lives there.
- `_post_operation` additionally requires `body["operation"]` to be a dict:
  callers pass the result through, and a bare dict would crash Django's
  response check with a 500 — the guard closes that path too.

### m20 — ingest shape validation before any write (4.2)

- The shape gate runs in the existing validation section BEFORE any DB write:
  bool confidence rejected (isinstance-bool check BEFORE the numeric check —
  Python bool subclasses int); whitespace-only root_cause rejected; citations
  null → `[]`, non-array → 400; roi non-dict-non-null → 400. Messages keep the
  `"field" in detail` style.
- Sentinel's actual push shape verified safe FIRST (nodes.py:261–315:
  citations always an array, roi absent, policy_reason nullable) — the
  normalization cannot break the live push. The create block passes the
  normalized `citations`/`roi` through.

### m21 — status read-check-write serialization (4.3), incl. the SQLite finding

- Landed shape: fetch-first inside `transaction.atomic()` (preserves the
  404 → 400 → idempotent-200 → transition order) + `select_for_update`, WITH
  a user-approved addition: a `_STATUS_LOCK` process lock (mirroring
  `_INGEST_LOCK`, v6 D3) wrapping the atomic block. The duplicate-201
  contract stays (v6 delta pinned it).
- WHY the addition — measured, not assumed. The approved literal scope
  (atomic + select_for_update) passes on Postgres but 500s on SQLite under
  genuinely concurrent EXECUTED posts. Experiment matrix (8 threads, barrier
  release):

  | Experiment | Result |
  | --- | --- |
  | Suite shared-cache in-memory DB | SQLITE_LOCKED (table lock), instant — 0/8 succeed |
  | File DB, rollback journal, deferred BEGIN (what Django atomic emits) | SQLITE_BUSY, instant — 1/8; SQLite refuses to retry a read→write lock upgrade |
  | File DB, WAL mode, deferred BEGIN | BUSY_SNAPSHOT + BUSY — 1/8; WAL does not save deferred |
  | File DB, write-first BEGIN IMMEDIATE | 8/8 clean in 0.06s — the busy handler serializes it, but Django cannot emit IMMEDIATE |
  | Busy-timeout sanity (held lock 5s) | blocked the full 5.2s then errored — the timeout works; the upgrade path is what SQLite won't retry |

- Root cause: Django's `transaction.atomic` emits a deferred `BEGIN` with no
  supported way to get `BEGIN IMMEDIATE`, and SQLite fails the lock upgrade
  instantly without busy retry — a SQLite+Django property, not m21-code-
  specific. The ingest tests pass only because `_INGEST_LOCK` prevents
  overlap. Decision (user, in-session): Option A — `_STATUS_LOCK` around the
  atomic block, mirroring `_INGEST_LOCK`; local DB work only, no outbound
  calls inside. The process lock is the SQLite layer (every deployment is
  single-process); `select_for_update` remains the Postgres multi-process
  layer (clause omitted on SQLite — feature flag off, verified safe). The
  docstring's old "atomic still serializes the writer" claim — disproved by
  the experiments — was corrected.
- Concurrency test: 8 barrier-released threads, all 200 EXECUTED, zero 5xx,
  row settles EXECUTED — deterministic across 5 repeat runs.

### m26 — ROI first-paint parity (4.4)

- `is_number` template filter (real int/float, bool excluded — 0 renders as a
  measurement; numeric strings rejected: the ROI wire carries JSON numbers
  only) guards every line of `_incident_roi.html`.
- Degradation matches the JS renderer exactly: base lines → "unavailable"
  without unit suffix (matches fmtMins/fmtSecs), adjustment lines → `&mdash;`
  (matches adjLine), time_saved → "unavailable"; zero renders numerically;
  negative keeps the warning semantics (roi-negative + warn glyph); `{}` roi
  and null roi degrade per the JS truthy/falsy branches.
- The six pinned accessor substrings survive via `{% with %}` bindings; a
  template-source pin test guards them. No blank " min"/" s" cells anywhere —
  verified by rendering probe across all seven ROI shapes before the tests
  were written.

### Tests (4.5) — 22 new; suite 138 → 160

- 6 shape-validation tests (bool/whitespace/citations/roi → 4xx naming the
  field + zero rows; null citations and null roi → 201 with normalized values).
- The status concurrency test (above).
- 8 ROI first-paint parity tests (legacy-v1/full/JSON-nulls/zeros/empty-dict/
  null/negative exact roi-value token lists + the dashboard end-to-end
  no-blank-units signature).
- 7 m19 proxy tests (non-JSON and non-object 200 bodies → 502 unavailable on
  feeds; MALFORMED envelopes on decision/acknowledge/reconcile/retry + the
  operation-missing dict).
- No Postgres legs required — the delta covers ingest/m20 only and the
  validation is engine-agnostic pre-DB.

## Group 5 — Scripts and harness (tasks 5.1–5.4)

### m30 — launcher failure atomicity (5.1)

- `holder_answers_health`: an occupied port is only claimed when the holder
  answers the expected health URL with 200; where the payload declares an
  identity (openwindow's health carries `"service"`), a different identity is
  a fault. person-api/sentinel carry no service key — the 200 is the strongest
  signal they offer (recorded in the code comment).
- `RUN_STARTED` tracks this-run services only; `rollback_run` terminates them
  via their pidfiles (TERM → 5s grace → KILL) and removes the pidfiles, never
  touching verified pre-existing holders. Every failure path (foreign holder,
  identity mismatch, readiness timeout) exits 1 through `abort_launch` BEFORE
  the stack-running banner — a partial stack is never declared running.

### m32 — teardown cannot orphan the temp database (5.2)

- `stop_children` reports per child and NEVER raises — the post-SIGKILL wait
  (the unguarded second `proc.wait`) is guarded too; one pathological child
  cannot skip the remaining children or the drop that rides on the function
  returning.
- The `live_stack` fixture is ONE try/finally with the create INSIDE the try
  (the old shape created the DB before the try and split cleanup across two
  paths): stop children → `teardown_temp_db` → rmtree, each step reporting
  instead of raising.
- `teardown_temp_db` drops, then verifies with the previously-never-called
  `db_exists()` — so even a drop that "succeeded" but left the database behind
  gets named — and records orphans in `_ORPHAN_DBS`.
- `pytest_terminal_summary` prints the loud named-orphan block with the exact
  manual drop command (the spec's "session summary" — immediate stderr alone
  can be captured away on a passing session).
- certify.py's signal-handler teardown and its normal finally both route
  through the same helper.

### m33 — retry-loop transient tolerance (5.3)

- `force_approval`'s per-attempt `assert resp.status_code == 200` is gone: a
  non-200 analyze response logs its status + body snippet, increments
  `transient_failures`, sleeps the attempt spacing, and continues within the
  budget. The exhaustion AssertionError carries both the tolerated-transient
  count and the last observed body fields — tolerance never masks a stuck
  policy path.

### Hand verification on the dev stack (5.4)

Environment: LLM :8000 up (omlx), Postgres :5432 up, stack ports 8001–8003
free at start. All seven checks:

1. Clean start: 3/3 ready, banner, pidfiles — exit 0.
2. Restart over healthy holders: all three "keeping the existing service"
   (holder health verified), banner, exit 0.
3. Kill script: all ports free.
4. Readiness failure (`SENTINEL_QWEN_MODEL=definitely-not-served` → Sentinel
   lifespan ModelNotServed fail-fast): the started person-api was rolled back
   (`rollback: stopped person-api`), exit 1, no banner, no pidfiles remain,
   ports free.
5. Foreign dummy listener on 8001: aborted at sentinel naming port + expected
   service, exit 1; person-api (started this run) rolled back; openwindow
   never started; the foreign holder itself untouched.
6. Fake-identity responder on 8003 (health claiming `"service": "sentinel"`):
   aborted at openwindow (identity mismatch), exit 1; the KEPT person-api and
   sentinel survived rollback untouched — this-run-only rollback scope proven.
7. Synthetic teardown: a raising child (`poll()` → RuntimeError) was reported
   on stderr and the loop continued to the real child (stopped, no exception
   escaped); a SIGTERM-ignoring child (handshake-armed, so the ignore is
   installed before the signal) died via SIGKILL escalation at exactly 10.0s;
   `teardown_temp_db` clean path verified against real Postgres (create →
   teardown → `db_exists` False); a simulated unrecoverable drop (monkeypatched
   `drop_temp_db` raise + `db_exists` True) recorded the orphan, printed the
   loud block with the manual drop command, and the terminal-summary hook
   printed the ORPHANED TEST DATABASES section.

Note: the first attempt at check 7's stubborn-child case raced — SIGTERM
arrived before the child installed its ignore handler (0.0s, default
disposition killed it). Re-run with a stdout handshake ("READY" before
arming) proved the real escalation path.

## Group 6 — Doc and settings truth (tasks 6.1–6.3)

- m24 (6.1): `SENTINEL_TIMEOUT = float(os.getenv("SENTINEL_TIMEOUT", "5.0"))`
  — read at import like every other env-backed setting; malformed values fail
  loudly at settings import (same posture as RAW_LOG_RETENTION_DAYS). The sole
  consumer re-verified at views.py:504 after group-4 line drift. README's
  documented default `5.0` stays accurate — env override smoke test:
  `SENTINEL_TIMEOUT=2.5` rides through to the setting.
- m25 (6.2): the stale v1 ROI key list (runbook_class, manual_estimate_minutes,
  tool_time_minutes, breakdown) corrected to the v2 RoiReport shape both
  renderers consume (manual_base_minutes, agent_seconds, tool_seconds,
  approval_wait_seconds, adjustment_factors signature/service/confidence,
  time_saved_minutes) in `models.py` help_text AND
  `0003_incident_raw_log_incident_roi.py:21`. Both edits carry the SAME
  string, so migration state stays consistent — `makemigrations --check`
  reports "No changes detected" (no new migration generated). Legacy-shaped
  test payloads (test_data_endpoint, test_dashboard LEGACY_ROI,
  test_ingest_contract) untouched — intentional legacy coverage.
- m23 (6.3): the phantom `DISABLE_MIGRATION_CHECKS = True` deleted from
  django_settings.py (zero matches in installed Django 5.2.17 — inert fake);
  settings smoke test confirms the attribute is gone.

## Group 7 — Verification and close

### 7.1 openspec validate

`openspec validate --all`: 7 passed, 0 failed. The only warnings are the
accepted >500-char requirement-text class (five across incident-dashboard,
live-integration-tests ×2, local-runtime, rca-pipeline) — series precedent.

### 7.2 Full battery

`caffeinate -is .venv/bin/python scripts/run_all_tests.py` — 5/5 suites
passed in 157.1s, zero failures, zero flakes:

| Suite | Result | Duration |
| --- | --- | --- |
| person-api | 113 passed | 46.1s |
| aiops-sentinel | 285 passed | 4.4s |
| openwindow | 160 passed | 0.3s |
| chaos | 15 passed, 2 skipped | 36.1s |
| integration (live LLM + Postgres) | 21 passed | 67.7s |

The integration suite genuinely ran (LLM :8000 + Postgres :5432 up) — the
m32-restructured `live_stack` fixture and the m33 retry-tolerant
`force_approval` both rode real E2E flows. Postgres test-DB state after the
run: unchanged — no ORPHANED TEST DATABASES block printed, and the listing
still shows only the 4 pre-existing orphans (5a8a7fbfae82, 6c5403972c71,
7834356fa1f2, bf7adf32c314); the battery's teardown left zero new ones.
(The first battery attempt died early — the shell command carried a
`| head -30` truncation that broke the runner's pipe mid-person-api; no
survivor processes, no state impact; the run above is the recorded battery.)

### 7.3 Known-flake protocol

Citation-fidelity and LLM-latency flakes: proved and retried, never fixed in
scope. Occurrences recorded here as they happen.

None in this run: every suite green first-try, no retries needed. The
protocol stands for future runs.

### 7.4 Close

This log is the evidence walkthrough. The tree stays uncommitted on `main`
(HEAD `8022fa7`) for the user's commit pass — the full v2–v9 remediation
delta plus this change's implementations. No git actions from this session.