# Proposal

## Why

The v2 pipeline is correct on the wire, but the Control Desk misinforms its operators. The incident table still renders v1 citation and ROI field names, so every row shows `trace — span —`, `runbook: unknown`, and "measured tool time unavailable"; ROI wall time is measured from the event timestamp, so a backfilled event books hours of "agent time" and the dashboard summed time saved to **−92.8 min**; a failed RCA at confidence 0.0 *earns* +60 min of credit; and incidents the policy gate routes to MANUAL_REVIEW look identical to ones awaiting approval — nothing tells the operator a human is needed. The UI is also visually plain next to modern control-desk expectations, and a fresh checkout 500s because the launcher never applies openwindow's migrations.

## What Changes

- Render the v2 citation shape (`kind`/`ref`/`quote`/`verified`) and v2 ROI fields (`manual_base_minutes`, `agent_seconds`, `tool_seconds`, `approval_wait_seconds`, `adjustment_factors`, `time_saved_minutes`) in the incident table; make the total-time-saved chip and per-incident value sign-aware (negative reads as a warning, never as success-green).
- Measure ROI `agent_seconds` from the server-receive time (`received_at`, set at analyze entry) instead of the event timestamp — honest for backfilled and manually-posted events; live-event behavior unchanged.
- Scale the confidence adjustment by confidence: credit = `60 × conf` (conf 0.0 earns 0), replacing `60 × (1 − conf)`. ROI unit tests updated to match.
- Additive wire change: Sentinel's ingest payload carries `policy_mode` + `policy_reason`; openwindow stores both (new nullable fields + migration); the dashboard shows a MANUAL_REVIEW badge with the reason, so operators can distinguish *queued* from *needs-a-human*.
- Dark Control Desk UI redesign per the approved mockup: dark palette, connection/health status pills, KPI cards with trend sparklines, filterable incident/approval table (tabs + search) with status/confidence badges, collapsible Reconciliation / Decision / Execution history drawers. The accessibility floor (real buttons, tab order, visible focus, aria-live, text-not-color-only) and the offline-friendly assets rule still hold.
- The launcher applies openwindow's migrations (`migrate --noinput`) before starting services, so a fresh checkout boots to a working dashboard.
- Close the test-net holes that let these ship: `compute_roi` unit tests (fresh / hours-old / future stamps, conf 0.0 and 0.9), a rendering contract test asserting the dashboard renders the fields the data endpoint actually serves, and a scripted backfilled-stamp scenario in the live harness.
- Fix USER_GUIDE wording: scenario A's expected routing is MANUAL_REVIEW (not "AUTO likely"), and scenario D demonstrates the honest backfill ROI.

## Capabilities

### New Capabilities

- `local-runtime`: what the local launcher guarantees — the full stack comes up in a servable state, migrations applied before the first request is served.

### Modified Capabilities

- `incident-dashboard`: incident table renders v2 citations and v2 ROI fields with sign-aware colors; MANUAL_REVIEW badge + reason; dark Control Desk theme (status pills, KPI cards with sparklines, filterable table, collapsible history drawers).
- `rca-pipeline`: ROI wall time measured from server-receive time; confidence adjustment scaled by confidence; ingest push payload carries `policy_mode` + `policy_reason` (additive).
- `live-integration-tests`: the harness gains a backfilled-stamp scenario asserting ROI stays honest for stale event timestamps.

## Impact

- `apps/openwindow/openwindow/templates/incidents/dashboard.html` (theme, table renderers, badges, drawers), `apps/openwindow/openwindow/incidents/views.py` (data endpoint passes new fields), `apps/openwindow/openwindow/incidents/models.py` (+ migration for `policy_mode`, `policy_reason`)
- `services/aiops-sentinel/aiops_sentinel/roi.py` (wall-time basis, confidence term), `api.py` (set `received_at`), `graph/state.py` (`received_at` on `GraphState`), `graph/nodes.py` (ingest payload policy fields)
- `scripts/launch_sentinel_ops.sh` (migrate step)
- Tests: `services/aiops-sentinel/tests/test_api_contract.py` (compute_roi unit coverage), `apps/openwindow/tests/test_dashboard.py` (rendering contract), live harness (backfill scenario)
- `USER_GUIDE.md` (scenario A/D wording)
- No external dependencies added; wire changes are additive only — no breaking contract changes.