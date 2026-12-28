# Tasks

## 1. Sweep foundation (verify the langgraph assumption first)

- [x] 1.1 Pin parked-thread detection against the installed langgraph (1.2.25): a test asserting `graph.aget_state(config)` exposes pending interrupts for a thread parked on `interrupt()`. If the surface differs, record the fallback heuristic from design.md D2 in the test file and switch the detection helper to it. Verified: pin test passes.
- [x] 1.2 Add `APPROVAL_SWEEP_INTERVAL_SECONDS: int = 60` to `config.py` (env `SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS` via existing prefix; values ≤ 0 disable the periodic sweep, startup pass still runs). Verified: unit test covers default value and the disable semantics.
- [x] 1.3 Store helpers: query PENDING rows with `expires_at <= now` (injected clock) and EXPIRED/ACKNOWLEDGED rows eligible for thread recovery. Verified: unit tests cover the TTL boundary (`expires_at == now` settles) and that APPROVED/REJECTED/AUTO_APPROVED rows are never selected.

## 2. Sweep orchestration and wiring (sentinel)

- [x] 2.1 Implement the settle-and-resume sweep: settle expired PENDING rows (`expire_pending_approval` + guarded operation transition), resume settled-but-parked threads via `Command(resume={"approved": False, "approved_by": "system:approval-sweep", "note": ...})` in the `api.py:1197` call shape with `durability=DURABILITY`; skip threads with no pending interrupt or at terminal state; log each settle/resume. Verified: unit tests with injected clock cover settle, recover (EXPIRED and ACKNOWLEDGED), skip, and idempotence on re-run.
- [x] 2.2 Wire the sweep into lifespan: startup pass beside `sweep_crash_window` (`api.py:152`) + background task at the configured interval, cancelled on shutdown, catch-all logging per sweep (never crash the app; startup failure logs but does not block boot). Update the "TTL sweep" comments at `api.py:1078`/`api.py:1103` to reference the real sweep. Verified: loopback app test where startup settles a pre-existing EXPIRED-and-parked row; a raising sweep does not take the app down.
- [x] 2.3 Contract test: a decision arriving after the sweep settled its row receives the unchanged `ALREADY_DECIDED`/`EXPIRED` response and never resumes the thread. Verified: test passes against the real endpoints.

## 3. ROI outcome stamping (sentinel)

- [x] 3.1 Derive `outcome` at finalize/compute_roi from existing graph state (executed / rejected / expired / manual_review / not_executed per design.md D4) and add it as an additive optional field on the ROI payload (`RoiReport`); no existing field changes. Verified: derivation matrix unit test covers all five outcomes and asserts the rest of the payload is byte-identical.
- [x] 3.2 Loopback graph test: expired approval → sweep runs → thread reaches END via the defensive path → ROI write-back carries `outcome: "expired"` with `tool_seconds: 0` and real `agent_seconds`. Verified: test passes end-to-end through the compiled graph.

## 4. Outcome-aware dashboard (openwindow)

- [x] 4.1 Rework `_incident_roi.html` branches: non-executed outcome renders the outcome line (expired/rejected/manual-review wording) with agent time kept and the time-saved headline suppressed; no-roi + `policy_mode=APPROVAL_REQUIRED` + not-executed renders the pending-approval message; roi without `outcome` renders as executed (legacy); roi-less non-pending keeps "unavailable". Pass `policy_mode`/`status` at the `_incident_row.html:40` include site. Verified: Django template tests cover the full five-way matrix including the legacy case.
- [x] 4.2 Cumulative savings filter in `views.py`: sum `time_saved_minutes` only for outcome `executed` or absent; expired/rejected/manual_review/not_executed contribute 0. Verified: tests cover exclusion of non-executed rows and legacy rows still counting.
- [x] 4.3 Document ROI card semantics (outcome lines, pending message, cumulative executed-only) in `USER_GUIDE.md` and the ROI section of `docs/dev/architecture.md`; mention the approval sweep where the approvals lifecycle is described. Verified: docs updated, no stale "unavailable"-only wording remains.

## 5. Integration verification

- [x] 5.1 Full suites green: sentinel unit suite (baseline 329 passed + new), integration suite (baseline 23 passed), plus `openspec validate approval-expiry-settlement`. Verified: sentinel 346 passed, openwindow 182 passed, integration 23 passed in 142.18s, openspec validate passes. (Interim runs had environmental LLM failures — 90s timeouts behind slow generations and one degenerate repetition-loop root cause; every test passed on current code and the clean run is 23/23. Also updated test_e2e_dashboard.py to the new ROI-card contract and enriched test_e2e_duplicate.py's failure message with both root_cause strings.)
- [x] 5.2 Live demo proof: restart the stack; the startup sweep settles the 10 currently parked zombie threads without a DB reset — dashboard shows the honest lifecycle (executed incidents with numbers, auto-executed, and expired incidents with the outcome line and no savings figure), cumulative chip counts only executed incidents. Verified: dashboard screenshots/HTML capture in `tmp/` (gitignored) or manual confirmation with the user. Verified: startup sweep resumed all 10 parked threads (0 failed), all 10 incidents carry `outcome: expired` with the rendered line "approval expired — not executed", no savings figures on expired cards, cumulative chip 189.55 = executed-only (96.21 + 93.34). Captures: `tmp/live-proof/dashboard.html` + `dashboard-data.json`; pre-sweep backups in `tmp/demo-backups/20261226T111411Z/`. Note: the first restart's write-backs failed because the launcher starts sentinel before openwindow (ConnectError, fail-closed by design); state was restored from the pre-sweep backup and sentinel restarted with openwindow up — no DB reset, same code path.

## Workflow follow-up

- Commits interleave with the pending `llm-output-boundary` commits (file sets are disjoint; stage by explicit paths). Every commit requires explicit user approval and uses a single-line message.
- Archive this change with the openspec-archive-change workflow only after implementation is verified and committed.
- Push to any remote only on separate explicit approval.