# Triage Record — sentinel-ops-v9

**Date:** 2026-12-19 · **Method:** three parallel read-only verifications of the 33 review Minors + the raw_log consumer gap against the current uncommitted working tree (review written 13 days before triage, ≈2026-12-06; v4–v8 landed since). Every verdict cites current file:line. This record is the commitment (design D1): fixes land only for findings marked FIX below.

**Scope decisions (user, via choice page, 2026-12-19):**
- Sentinel set: **fault-reachable** — fix m5, m8, m9, m12, m15, m16; defense-in-depth gaps needing a code change to trigger (m4, m6, m7, m11) stay won't-fix.
- openwindow extras: **m21 lock + m23/m25 doc-truth** — fix the status-transition TOCTOU, delete the phantom setting, correct the stale ROI help_text; duplicate-201 stays (v6's delta pinned it, tests lock it).

## Dispositions

| ID | Verdict | Disposition | Current location |
|----|---------|-------------|------------------|
| m1 | ALIVE, hygiene | WON'T-FIX | `store/operations.py:70,84,92`, `api.py:439` — dead `decided_at` column on the wire; contract cleanup, not behavior |
| m2 | ALIVE, hygiene | WON'T-FIX | `graph/workflow.py:48-49` — tautological assert, stripped under -O |
| m3 | ALIVE, hygiene | WON'T-FIX | `roi.py:150` — fail-open `else 1.0`, dead under current topology |
| m4 | ALIVE, unreachable | WON'T-FIX | `tools/handlers.py:661,666-667` vs `:677,680` — failure-signal-for-success needs a concurrent row deletion; no such writer exists (user decision: deferred) |
| m5 | ALIVE | **FIX** | `store/db.py:188-190` (`parse_utc` no tzinfo guard) + `tools/handlers.py:246,287` comparisons — one naive timestamp TypeErrors the whole telemetry tool call, contradicting "skipped, never guessed" |
| m6 | ALIVE, unreachable | WON'T-FIX | `tools/handlers.py:553` — NULL `expires_at` skips TTL gate; both gate call sites pass a TTL (user decision: deferred) |
| m7 | ALIVE, unreachable | WON'T-FIX | `tools/handlers.py:589-591` — wire URL from frozen row; v5's single whitelist constant makes divergence structural (user decision: deferred; false comment noted) |
| m8 | ALIVE | **FIX** | `tools/handlers.py:726-739` — blanket except mislabels JSON/KeyError/TypeError faults as "telemetry endpoint unreachable", no logging |
| m9 | ALIVE | **FIX** | `tools/handlers.py:229-232` — `asyncio.gather` default orphans the sibling request when one leg fails (person-api down is a normal failure mode) |
| m10 | ALIVE, hygiene | WON'T-FIX | `llm/client.py:125` — fresh client per attempt; churn, correctly closed |
| m11 | ALTERED | WON'T-FIX | `llm/preflight.py:44` — element-level guard landed (isinstance check); top-level `data.get` outside try remains, unreachable against omlx's object shape (user decision: deferred) |
| m12 | ALIVE | **FIX** | `rag/index.py:460` (write phase `:358-393`), `api.py:327-332` — reindex endpoint can 500 on a write fault, contradicting its own "degraded corpus is never a 5xx" promise (`api.py:319-320`) |
| m13 | ALIVE, hygiene | WON'T-FIX | `cli.py:163` — missing `encoding="utf-8"`; the user's own won't-fix example class |
| m14 | ALIVE, hygiene | WON'T-FIX | `cli.py:420-440` — trailing silent-success return |
| m15 | ALIVE | **FIX** | `config.py:21,84` — CWD-relative `env_file`/`STATE_DB_PATH` vs rag/index.py:210-212's "CLI runs from anywhere"; running the CLI elsewhere silently opens a DIFFERENT sqlite |
| m16 | ALIVE | **FIX** | `tools/handlers.py:160` — `_incident_fp` joins fields with unescaped `\|`; a pipe in target_resource collides fingerprints (single-sourced with `rag/index.py:56`) |
| m17 | ALIVE, hygiene | WON'T-FIX | `rag/index.py:517,525` vs cli/api constructors — two sources of retrieval k; default coincidentally matches RAG_TOP_K |
| m18 | ALIVE, hygiene | WON'T-FIX | `tools/handlers.py:132-142` vs `rag/index.py:333-344` — duplicated incident-fetch contract; below extraction bar |
| m19 | ALIVE | **FIX** | `views.py:463,655,709,797` — unguarded `resp.json()` on 200s → JSONDecodeError → Django 500; only `:783` is guarded. Contradicts the module's own contract comment (`:449-450`) |
| m20 | ALIVE | **FIX** | `views.py:67,69,139,144` — all four gaps reproduced empirically: bool confidence stores 1.0; whitespace root_cause passes; `citations: null` → unhandled IntegrityError **500** (worse than reviewed — model is NOT NULL); non-dict roi stores as-is |
| m21 | ALIVE | **FIX (lock only)** | `views.py:361-384` — read-check-write with no lock/transaction. Duplicate-201 at `:132` WON'T-FIX (v6 delta pinned it, tests lock it; changing it is a spec change beyond approved scope) |
| m22 | ALTERED, hygiene | WON'T-FIX | `django_settings.py:12` — dev SECRET_KEY documented; DEBUG default flipped to false since review; launcher's `DJANGO_DEBUG="true"` is deliberate for local dev |
| m23 | ALIVE | **FIX** | `django_settings.py:63` — `DISABLE_MIGRATION_CHECKS` verified zero matches in installed Django 5.2.17; inert fake setting, delete |
| m24 | ALIVE | **FIX** | `README.md:139` vs `django_settings.py:108` — README documents `SENTINEL_TIMEOUT`; code hardcodes 5.0. Knob HAS a consumer (`views.py:435`) → wire `os.getenv` per task 6.1 |
| m25 | ALIVE | **FIX** | `models.py:63-66` + `migrations/0003:21` — v1 ROI key list in help_text while both renderers use v2 keys. Legacy-shaped test payloads stay (intentional legacy-case coverage) |
| m26 | ALIVE (confirmed after a false dead-signal) | **FIX** | `templates/incidents/_incident_roi.html:8-17` vs `dashboard.html:601-604,619-625` — missing keys resolve to `''`, `is not None` passes, renders blank `" min"` where JS shows "—"/"unavailable". Empirically rendered with the repo's Django 5.2.17. NOTE: an initial grep declared this dead — it searched the app package dir; templates live in `openwindow/templates/incidents/` |
| m27 | ALIVE, hygiene | WON'T-FIX | `views.py:639/650, 697/705, 770/793` — UNREACHABLE/REFUSED mapping triplicated; refactor tax, no behavior change |
| m28 | ALIVE, hygiene | WON'T-FIX | `django_settings.py:19-20` — inert auth/contenttypes apps; removal changes migrate behavior (drops tables), riskier than it looks |
| m29 | **DEAD** | STRUCK | `README.md:107-110`, `models.py:99`, migration 0005 — claim already corrected; index now `(target_resource, created_at)`; README no longer says the index drives suppression |
| m30 | ALIVE | **FIX** | `scripts/launch_sentinel_ops.sh:58-61,70-76,99` — port-skip without holder verification, no rollback on readiness failure, unconditional banner. Kill-script `pkill` breadth noted (`kill_sentinel_ops.sh:47`) — anchored-pattern fix out of v9 scope unless trivial |
| m31 | ALIVE, deliberate | WON'T-FIX | `launch_sentinel_ops.sh:82` — OTEL_TEST_MODE on standard launch is required by chaos/e2e fault injection (`conftest.py:242`); accepted trade-off |
| m32 | ALIVE | **FIX** | `integration/conftest.py:379` (create before try), `:339-345` (second `proc.wait` unguarded), `:437-439` (stop_children before drop), `:167` (drop raises). `db_exists()` exists, never called. v7's process-group kill makes every suite timeout a deterministic orphan — loud orphan reporting is the inside-fix; SIGKILLed pytest remains an accepted limitation |
| m33 | ALIVE | **FIX** | `integration/tests/e2e_helpers.py:202-210` — `assert resp.status_code == 200` on every attempt (:205); one transient 5xx fails the test despite 300s budget |
| GAP | **ACTIVE** | **FIX** | raw_log consumer gap (see below) — the only live behavior-facing Sentinel defect |

## The raw_log consumer gap (confirmed live)

v8 trimmed `raw_log` off `/dashboard/data/` (queryset `.only(...)` at `views.py:294-306`; row keys at `:227-239` exclude it). Both Sentinel consumers were not migrated and **silently get nothing today**:

1. **`get_trace_context`** (`tools/handlers.py`): `_fetch_incidents` (:132-142, shared `deps.http`) → `raw_log = str(inc.get("raw_log") or "")` (:194) always `""` → trace-id-in-log match (:195) can never fire; `TraceContext.raw_log_excerpts` (`tools/models.py:93`) permanently `[]`. No error, no warning. (`list_recent_incidents` never reads raw_log — unaffected; the proposal/delta originally misnamed it, corrected in the delta.)
2. **RAG incident corpus** (`rag/index.py`): `_fetch_incident_docs` (:333-344, self-built client) → `raw_log` (:302) always `""` → the "Raw log excerpt:" body line (:308-309) never added; corpus silently loses log evidence; `content_hash` shifts once, then stabilizes.

**Evidence endpoint contract (current):** `GET /dashboard/incidents/<int:pk>/raw-log/` (`views.py:317-332`, `@require_GET`) → 200 `{"raw_log": <text|null>}` (null rides for missing/pruned) · 404 `{"detail": "Incident not found"}`.

**Fix direction:** both consumers fetch per-incident from the evidence endpoint, best-effort; `get_trace_context` filters candidates first (citation match) then fetches logs only where needed to avoid N+1 over the whole window; pruned/null/unreachable → excerpt omitted-and-marked, incident still contributes, failure logged.

## Won't-fix summary (16)

m1, m2, m3, m4, m6, m7, m10, m11, m13, m14, m17, m18, m22, m27, m28, m31 — hygiene or unreachable-today defense-in-depth (reasons per row above; m4/m6/m7/m11 deferred by explicit user decision). Plus m21's duplicate-201 half (spec-pinned). Struck: m29 (dead — already fixed in tree).

**Fix set (17 items):** GAP, m5, m8, m9, m12, m15, m16, m19, m20, m21(lock), m23, m24, m25, m26, m30, m32, m33 — 17 items incl. the gap.