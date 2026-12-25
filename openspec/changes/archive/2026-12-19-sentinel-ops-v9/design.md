# Design

## Context

The v2+v3 review's C1 and M1–M9 shipped across v4–v8 (all archived 2026-12-19, main specs synced). What remains is the Minor backlog (m1–m33) plus one functional regression v8 introduced: the dashboard poll trim moved `raw_log` off `/dashboard/data/`, but two Sentinel consumers still read it from there — `rag/index.py`'s incident-resolution source and `tools/handlers.py`'s `list_recent_incidents`. Both now silently get an empty excerpt (pre-triage scan confirmed both read sites unchanged).

The review is 13 days old and v4–v8 rewrote substantial parts of the touched files, so several findings have shifted or died. Pre-triage scan of the current tree:

- **Alive (verified this session):** m4 (unguarded `operation['action']` at handlers.py:590/:667), m6 (NULL `expires_at` silently skips the TTL gate, handlers.py:553), m15 (CWD-relative `env_file`/`STATE_DB_PATH`), m19 (narrowed — envelope shape is guarded post-parse at :463ff, but `resp.json()` itself is unguarded at :463/:655/:709/:797 → JSONDecodeError on a 200 with malformed JSON), m20 (length validation exists per v6, but bool-confidence passes `isinstance(True, int)` and whitespace-only `root_cause` passes), m30 (port collision → skip + `return 0`, no holder verification; readiness failure → `return 1` with no rollback), m32 (teardown ordering: `stop_children` can raise before `drop_temp_db`; three orphan DBs exist as historical evidence), m33 (`assert resp.status_code == 200` on every retry attempt — one transient 5xx fails the test).
- **Likely dead or moved:** m26 (no `adjustment_factors` reference remains anywhere under `apps/openwindow/openwindow/incidents/` — the renderer diverged or was rewritten), m21's duplicate-201 (v6 changed the response contract), m29's dedup-index claim (v6 changed the index; the README claim is stale twice over but the underlying "no constraint enforces suppression" half may still stand).

## Goals / Non-Goals

**Goals:**
- One triage pass that produces a definitive per-finding disposition (fix / strike-as-dead / won't-fix-hygiene) against the current tree — no fix lands on unverified review text.
- Fix the behavior-facing survivors and the raw_log consumer regression.
- Correct shipped docs whose claims are false (m24, m29) — the v8 doc-truth precedent.
- Leave a defensible audit trail: every strike and every won't-fix carries a reason in the triage record.

**Non-Goals:**
- Hygiene-only Minors (dead asserts, style, duplication, doc-comment nits) — recorded, not fixed.
- Ingest rate limiting (v8's README trigger note stands: add when a real abuse/noisy-neighbor signal exists).
- Citation-fidelity flake policy, FAILED-ops dashboard tension, timeout layering, MCP tokenization — deferred with triggers recorded.
- Destructive cleanup: dropping the three orphan test DBs and pruning dev-DB walkthrough rows stay user-owned.
- Any v4–v8 behavior regression — this sweep only adds; if a fix breaks a v4–v8 guarantee, the fix is wrong, not the guarantee.

## Decisions

### D1 — Triage gate before any fix
Task group 1 re-verifies all 33 Minors + the raw_log gap against HEAD and writes `triage.md` in the change directory: per finding — location (current line numbers), disposition (FIX / DEAD / WONTFIX), evidence, and for WONTFIX the reason. The fix groups below are candidate sets from the pre-triage scan, not commitments; the triage record is the commitment. **Why:** fixing from a stale review wastes effort and risks "fixing" code v4–v8 already rewrote differently. **Alternative rejected:** fix-all-from-review — rejected because the scan already found at least one likely-dead finding (m26) and m19/m20/m29 are demonstrably altered.

### D2 — Behavior-facing fix bar
A Minor is fixed only if it changes observable behavior, failure handling, or robustness (a wrong signal, a 500 where a 4xx belongs, a silent skip, a fabricated value, a launcher that lies). Everything else is WONTFIX-with-reason. Candidate set from the scan: m4, m5, m6, m7, m8, m9, m11, m15, m16 (Sentinel robustness), m19, m20 (openwindow), m26 (if the divergence still exists somewhere), m30 (launcher), m32 (teardown), m33 (retry). **Why:** the user's chosen policy — 33 hygiene fixes would drown the behavior-facing ones in diff noise.

### D3 — raw_log consumers point at the evidence endpoint
Both consumers fetch `GET /dashboard/incidents/{id}/raw-log/` per incident, best-effort: on unreachable/404/pruned, the incident still contributes its other fields and the excerpt is omitted-and-marked, never fabricated. The fetch is per-incident (the consumers already iterate incidents; no batch endpoint exists and one is not warranted for corpus-build/tool-call volume). **Why:** it is v8's designed wire path; the consumers simply never migrated. **Alternative rejected:** re-add `raw_log` to the poll payload — that reverts v8's core trim and its stated rationale.

### D4 — Doc-truth exceptions
m24 (README documents `SENTINEL_TIMEOUT`; code hardcodes 5.0) and m29 (README overstates the dedup index) get corrected even though they are "docs" — a shipped false claim is a behavior defect in the only interface operators have. m29's fix must re-verify against v6's current index state, not the review's description.

### D5 — Teardown and retry hardening keep their failure semantics
m32's fix orders and guards teardown so neither step can skip the other, but a genuinely unrecoverable drop still surfaces as a named orphan in the session summary — the fix removes the *silent* leak mechanism, it does not promise leaks are impossible (SIGKILLed pytest still skips everything). m33's fix tolerates transient 5xx but budget exhaustion still fails with the transient count in the message — tolerance must not mask a stuck policy path.

## Risks / Trade-offs

- **Triage shrinks or reorders the fix groups** → acceptable by design; the spec deltas describe target behavior that survives triage (they specify contracts, not review-item numbers), so a dead finding means less code, not a spec rewrite. The one contract that could die: the ingest shape-validation delta, if triage finds the gaps already closed — verify m20's citations/roi handling before implementing that group.
- **Per-incident evidence fetch adds N round-trips to corpus rebuild** → bounded (executed incidents within the resolution window), best-effort, and only on reindex/list — not on the poll path. Acceptable.
- **Launcher rollback could kill a service the operator started deliberately** → rollback only touches services whose pidfiles THIS run wrote (pre-existing pidfiles are never touched); the port-holder check exists precisely to avoid claiming someone else's stack.
- **m33 tolerance could hide a real regression** (e.g. a permanent 5xx from a v9 bug looks like "transient") → the budget-exhaustion message carries the tolerated-failure count and statuses, so a wall of 5xxs is visible in the failure text.