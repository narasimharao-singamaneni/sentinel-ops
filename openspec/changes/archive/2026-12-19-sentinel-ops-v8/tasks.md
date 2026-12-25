# Tasks

## 1. Light poll payload (M9 trim)

- [x] 1.1 Drop `raw_log` from `_incidents_payload` and narrow the poll queryset with `.only(...)` over the light fields (id, root_cause, confidence, status, target_resource, citations, dry_run_payload, roi, policy_mode, policy_reason, created_at) so the heavy column is never loaded for the poll; keep every field the guide's JSON-row walkthrough documents (USER_GUIDE:100-106) on the wire; verify: `/dashboard/data/` rows carry the light key set and no `raw_log` key, counts/totals unchanged, null-ROI behavior unchanged (uv run pytest tests/ -q from apps/openwindow)

## 2. On-demand raw log (M9 trim)

- [x] 2.1 Add the read-only evidence endpoint `GET /dashboard/incidents/<pk>/raw-log/` (require_GET, 404 on unknown id) returning `{"raw_log": ...}` — `null` when the log is absent or pruned, which the renderer treats exactly as today's falsy handling (no `<pre>` block): a pruned incident's evidence opens with an honest empty state, never "undefined" or a crash; wire the dashboard's evidence details (`<details class="citations">`) to fetch it lazily on first open, cached per row `data-id`, filling the raw-log block in re-rendered rows — the initial server-side render keeps `raw_log` inline (`_incident_row.html` untouched); verify: the endpoint returns the seeded incident's raw log, 404s on unknown id, rejects POST, returns null for a pruned/absent log, and the details-toggle populates the block (uv run pytest tests/ -q from apps/openwindow)
- [x] 2.2 Rewrite the two payload-shape tests for the split contract: `test_data_endpoint.py:79` field list drops `raw_log` (asserted via the evidence endpoint instead) and `test_dashboard.py:428` `test_payload_keys_match_template_accessors` splits — light keys on the wire, `raw_log` verified through the evidence endpoint (the old "server paint and JS renderer read the same keys" contract is deliberately superseded); verify: both tests green against the new shape (uv run pytest tests/ -q from apps/openwindow)

## 3. Raw-log retention (M9 retention)

- [x] 3.1 Add the management command `prune_raw_logs [--days N]` (default N from `OPENWINDOW_RAW_LOG_RETENTION_DAYS`; unset with no flag → "retention not configured", exit 0, inert): sets `raw_log = NULL` on incidents older than N days with non-null raw_log via a single `.filter(...).update(raw_log=None)` — incidents, citations, dry-run payloads, and policy fields untouched; prints the pruned count; verify: eligible old rows pruned while everything else survives, non-eligible rows untouched, inert when unconfigured, idempotent re-run — and `.only(...)` / `.filter(...).update()` behave identically on both engines (SQLite dev, the battery's PostgreSQL harness) (uv run pytest tests/ -q from apps/openwindow)

## 4. Documented posture + guide accuracy

- [x] 4.1 Add the openwindow README notes: (a) retention — `prune_raw_logs` is opt-in, off by default, automation is a cron/launchd wrapper around the command; (b) throttle trigger — the ingest surface is unthrottled by design on a loopback single-operator stack; any bind beyond loopback (reverse proxy, container port exposure, multi-host) adds request throttling before exposure; v4's control token gates who may post, throttling gates how fast; verify: README reviewed against design D2/D3
- [x] 4.2 Fix `USER_GUIDE.md:152` — the target-resource claim aligns with line 98 and the wire: the dashboard shows a NEW incident for target resource `person-api` (ingest posts the service as `target_resource` — no path suffix; the request path feeds the endpoint fingerprint, not the target), replacing the overpromise ``person-api:/api/v1/active/workers/<worker-id>``; tasks-only — the guide owns no spec requirement, and the poll-trim does not touch the walkthrough (its field list never included `raw_log`); verify: line 152 and line 98 make the same format claim, grep shows no remaining `person-api:/api` path-suffix claim in the guide

## 5. Integration

- [x] 5.1 Full battery green: `uv run pytest tests/ -q` from apps/openwindow, then `uv run python scripts/run_all_tests.py` (exit 0); manual walkthrough: open the dashboard, poll `/dashboard/data/` (no `raw_log` key in rows), open a row's evidence details (raw log fills), run `prune_raw_logs --days 0` against a seeded old incident (raw log NULL, incident intact); walkthrough recorded in this change's log.md

## Workflow follow-up

- Spec stacking: v8's `Dashboard data endpoint` MODIFY targets the main-spec text — v3 does not touch that requirement, so v8 validates independently of v3's archive state. v8's code stacks on v3's uncommitted working-tree changes.
- Deferred items with triggers live in design D-Deferred: `_counts` query consolidation, delta polling, automatic retention scheduling.
- Commits are user-owned: the operator commits this change after implementation and the full battery are green (the agent never runs `git commit`/`git push`). Archive `sentinel-ops-v8` only on explicit operator instruction. v8 is code-independent of v4/v5/v6/v7 (openwindow views + template + one new command + docs + one guide line).