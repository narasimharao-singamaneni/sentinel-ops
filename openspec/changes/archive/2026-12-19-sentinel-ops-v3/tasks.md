# Tasks

## 1. ROI honesty (Sentinel)

- [x] 1.1 Stamp `received_at` (server clock) on `GraphState` at analyze entry in BOTH entry points — `api.py::analyze_endpoint` and `cli.py::cmd_analyze` (which builds its own initial state and would otherwise leave the field missing) — and give `GraphState.received_at` a clock-based `default_factory` fallback so `compute_roi` never receives None; carry it through the graph; verify with Sentinel unit tests asserting the field is set and within the request window on both paths (uv run pytest from services/aiops-sentinel)
- [x] 1.2 Rework `roi.py::compute_roi`: `agent_seconds = finalize − received_at` (event timestamp never the basis) and confidence credit `60 × conf` replacing `60 × (1 − conf)`; add direct unit tests for fresh / hours-old / future stamps and conf 0.0 / 0.9; verify: uv run pytest tests/ -k roi green
- [x] 1.3 Move the best-effort ingest push from the diagnose stage into the policy gate — after the outcome is decided and the approval row written, before the interrupt — with `policy_mode` + `policy_reason` added to the payload; guard the push so it fires ONLY on initial gate entry (at node entry, before any write of this execution, no prior approval or operation row exists for `thread_id`) and is skipped on `Command(resume=...)` replay, since LangGraph re-executes the interrupted node from the top; verify: contract tests assert the push fires for all three policy outcomes (a pending-approval incident lands before the interrupt), the payload carries the policy fields, and a `test_hitl.py` test asserts resuming an APPROVAL_REQUIRED thread does not fire a second ingest POST

## 2. openwindow policy fields

- [x] 2.1 Add nullable `policy_mode` (choices AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW) and `policy_reason` (text) to `Incident` with one additive migration; verify: `manage.py makemigrations --check` reports the migration and `migrate` applies cleanly on a fresh SQLite database
- [x] 2.2 Ingest view stores the optional policy fields (absent → null, creation otherwise identical) and `/dashboard/data/` passes both through raw; verify: openwindow tests cover ingest with and without the fields and the data-endpoint payload shape (uv run pytest from apps/openwindow)

## 3. Dashboard truth + Control Desk look

- [x] 3.1 Rewrite the incident-table renderers to v2 shapes — citations as kind/ref/quote/verified, ROI as manual_base / agent / tool / approval-wait / adjustments / time_saved — with sign-aware colors on the cumulative chip and per-incident values, and a "no remediation payload — manual review" block instead of a bare `{}`; add the rendering contract test (data-endpoint payload fields match the template's accessors; template source contains none of `source`, `snippet`, `runbook_class`, `tool_time_minutes`); verify: contract test green and existing dashboard tests green
- [x] 3.2 Render the MANUAL_REVIEW badge with the policy reason as text on flagged rows; verify: seeded-incident test shows badge + reason for MANUAL_REVIEW and no badge + no error for legacy null-policy rows
- [x] 3.3 Rebuild the template as the dark Control Desk per design D5: token layer on `:root`, top-bar connection/health/cadence pills, KPI cards with in-memory sparklines (empty until two samples), filter tabs + search over the fetched rows, collapsible Reconciliation / Decision / Execution drawers with `aria-expanded`; the incident table is strictly read-only — no per-row Approve/Reject/Acknowledge controls (the Approval Queue proxy section remains the sole decision surface per the frozen v2 contract; the Reconciliation queue keeps its reconcile/retry controls); preserve the accessibility floor, offline assets, and plain-text poll-failure lines; verify: dashboard tests green (updated where byte assertions move) plus a manual browser walkthrough of keyboard approval and filter tabs
- [x] 3.4 Update USER_GUIDE.md: scenario A's expected routing is MANUAL_REVIEW, scenario D demonstrates the honest backfill ROI, and the launch note matches the new migrate step; verify: guide scenarios match the spec wording on review

## 4. Ops and integration

- [x] 4.1 Add `manage.py migrate --noinput` for openwindow's configured database before service start in `scripts/launch_sentinel_ops.sh` (idempotent; a migrate error aborts the launch with a clear message); verify: launcher run against a wiped dev DB boots to a dashboard that serves without database errors
- [x] 4.2 Add the backfill scenario to the live harness (event timestamped hours in the past; assert honest `agent_seconds` and no stamp-driven negative time saved); verify: the harness section runs green against the live stack
- [x] 4.3 Integration: `scripts/run_all_tests.py` fully green and a manual walkthrough of guide scenarios A–D on the dark dashboard; verify: suite exit 0 and the walkthrough recorded in this change's log

## Workflow follow-up

- Commit the change and archive `sentinel-ops-v3` only after explicit user approval (no commits without it).