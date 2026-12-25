# Proposal

## Why

The v2+v3 code review's C1 and M1–M9 are remediated across v4–v8 (all archived). What remains is the Minor backlog — 33 findings spanning Sentinel core (m1–m18), openwindow (m19–m29), and scripts/integration/chaos (m30–m33) — plus one functional regression v8 introduced: the dashboard poll trim left two Sentinel consumers (`rag/index.py` incident-resolution source, `tools/handlers.py` trace-correlation) reading `raw_log` off `/dashboard/data/`, where it no longer rides. The review is now 13 days old and v4–v8 rewrote substantial parts of the touched files (views.py validation and dedup, handlers.py settle vocabulary, README, indexes), so some findings have shifted or died — the sweep must re-verify before fixing, not fix from the review text.

## What Changes

- **Triage pass first**: every Minor and the raw_log gap is re-verified against the current tree; findings already resolved or altered by v4–v8 are struck with evidence, the rest are classified behavior-facing or hygiene. Outcome: 16 fixes + the gap, 1 struck dead (m29), 16 won't-fix records (`triage.md`).
- **Fix behavior-facing survivors only** (per user direction; set locked by triage): m5/m8/m9/m12/m15/m16 (Sentinel robustness, each fault-reachable today), m19 (unguarded `resp.json()` on 200 responses — 4 call sites), m20 (ingest validation gaps: `bool` passes as confidence, whitespace-only `root_cause`, `citations: null` → unhandled 500, arbitrary `roi` shape), m21-lock (unlocked status transition; the duplicate-201 contract stays per the v6 delta), m26 (first-paint vs post-poll ROI renderer divergence), m30 (launcher partial-failure without rollback), m32 (teardown can orphan test DBs — three already exist), m33 (`force_approval` retry fails on transient 5xx). Hygiene and unreachable-today defense-in-depth findings — including m4/m6/m7/m11, deferred by explicit user decision — are recorded as won't-fix with reasons in `triage.md`, not fixed.
- **Fix the raw_log consumer gap**: both consumers point at the v8 evidence endpoint (`GET /dashboard/incidents/<pk>/raw-log/`) for the log text, degrading honestly to an empty excerpt when the log is null or pruned.
- **Doc-truth exceptions** (v8 precedent): findings whose only defect is a false claim about the system get corrected — m24 (README documents `SENTINEL_TIMEOUT`; the knob has a live consumer, so it gets wired rather than deleted), m25 (ROI help_text stuck on v1 keys both renderers no longer read), m23 (phantom `DISABLE_MIGRATION_CHECKS` setting — zero matches in installed Django). m29 was struck at triage: the README dedup-index claim is already accurate in the current tree.
- **Deferred with triggers recorded**: ingest rate limiting (v8's README trigger note stands), citation-fidelity flake policy, FAILED-ops dashboard tension, timeout layering, MCP tokenization (v4 trigger), orphan-DB drop and dev-DB row cleanup (destructive, user-owned).

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `rca-pipeline`: the `get_trace_context` MCP tool (its trace-id-in-log search and raw-log excerpts) and the incident-resolution RAG source consume raw logs through the evidence endpoint instead of the trimmed poll payload — a wire-contract behavior change for both.
- `incident-dashboard`: ingest validation tightens from length-only to the full field-shape contract (confidence is a number, not a bool; root_cause must carry content; citations/roi shapes validated) — extends the existing ingest contract requirement.
- `local-runtime`: the launcher gains failure atomicity — a port holder that is not the expected service aborts the launch, and a failed launch rolls back the services it started.
- `live-integration-tests`: harness teardown is failure-proof (the temp-DB drop cannot be skipped by a teardown raise) and the approval-path retry tolerates transient analyze 5xx without failing the test.

## Impact

- `services/aiops-sentinel/aiops_sentinel/`: `tools/handlers.py` (raw_log reads, robustness fixes), `rag/index.py` (incident-source raw_log read + write-phase guard), `store/db.py` (naive-timestamp guard), `config.py` (path anchoring).
- `apps/openwindow/openwindow/incidents/views.py`: ingest validation, proxy JSON guards, status-transition lock, ROI renderer parity; `templates/incidents/_incident_roi.html`.
- `scripts/launch_sentinel_ops.sh`: port-owner check and rollback.
- `integration/conftest.py`, `integration/tests/e2e_helpers.py`: teardown ordering and retry tolerance.
- Docs: `README.md` (config table accuracy).
- Test suites: per-fix unit coverage; battery re-run at the end.