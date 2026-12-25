# Proposal

Part of the v2+v3 code-review remediation series (C1 + M1–M9). This change carries **data hygiene + guide accuracy**: M9's remaining halves — the dashboard poll re-transferring the entire incident set (including the heaviest column) every 10 seconds per open tab, and `raw_log` having no retention anywhere — plus the documented rate-limit trigger and the one carried USER_GUIDE flag (line 152, target-resource format overpromise). openwindow-only footprint (plus one guide line). Commits are user-owned: the operator commits after implementation and testing; the agent never runs `git commit`/`git push`.

## Why

**M9 (poll-trim half) — every open tab re-downloads everything, every 10 seconds.** The dashboard's poll (`dashboard.html:526` `POLL_MS = 10000`) hits `GET /dashboard/data/`, which serves `Incident.objects.all()` through `_incidents_payload` (views.py:156-178) — every column of every incident, including `raw_log`, the one heavy field: capped at 8KB per row upstream (state-schema cap, documented at nodes.py:131-134) but re-transferred to every open tab on every tick, forever. The JS poll renderer rebuilds rows from the payload (`dashboard.html:646` renders `inc.raw_log` inline), so the field rides the poll today. At dashboard scale (dozens to hundreds of incidents after chaos storms) this is loopback-cheap but architecturally wrong: the poll's job is to keep counts and rows current, not to re-deliver evidence text the operator may never open.

**M9 (retention half) — unbounded storage, no expiry anywhere.** `raw_log` is an unbounded `TextField` (models.py:50-53) with no retention mechanism in openwindow — grep-verified: zero matches. Every storm incident keeps its evidence text for the life of the database. The review's framing: combined with C1's unauthenticated ingest (fixed in v4), this was a storage-bloat vector; v4 closes the who, this change closes the how-much and how-long.

**M9 (rate-limit half) — documented trigger, not a throttle.** Zero throttle/ratelimit matches across all Python files. The stack is loopback-only, single-operator (`launch_sentinel_ops.sh` binds 127.0.0.1); a throttle today would be ceremony. The honest artifact is a documented trigger: any exposure beyond loopback adds throttling *before* exposure.

**USER_GUIDE:152 — the guide overpromises the target-resource format.** Line 152 claims the dashboard shows a NEW incident for target resource ``person-api:/api/v1/active/workers/<worker-id>``. The code says otherwise: ingest pushes `"target_resource": state.incident.service` (nodes.py:282), and the reporter posts `service: SERVICE_NAME` = `"person-api"` (error_reporter.py:30, :92) — no path suffix, anywhere. Line 98 of the same guide states it correctly ("ingest posts the service as `target_resource` — no path suffix"). Line 152 contradicts line 98 and the wire. Tasks-only fix — the guide owns no spec requirement.

## What Changes

- **Poll payload goes light** — `raw_log` leaves `/dashboard/data/`; the poll keeps every field the guide's JSON-row walkthrough documents (root_cause, confidence, citations, policy_mode/policy_reason, dry_run_payload, roi, status, target_resource, timestamps). The queryset narrows (`.only()`) so the heavy column is never loaded for the poll, not merely dropped at serialization.
- **Raw log becomes on-demand** — new read-only endpoint `GET /dashboard/incidents/<pk>/raw-log/` (404 on unknown id); the dashboard fetches it when the operator opens a row's evidence details, so the evidence surface stays reachable without riding every poll. The initial server-side render keeps `raw_log` inline (one-time page cost, template untouched).
- **Opt-in raw_log retention** — management command `prune_raw_logs [--days N]` (default from `OPENWINDOW_RAW_LOG_RETENTION_DAYS`; unset = off): sets `raw_log = NULL` on incidents older than N days. Incidents, citations, and dry-run payloads are untouched — only the heavyweight evidence text expires. Off by default: pruning destroys evidence, so the operator opts in; automation is a documented cron/launchd wrapper, not a built-in sweep.
- **Rate-limit trigger documented** — a short note in the openwindow README: the ingest surface is unthrottled by design on a loopback single-operator stack; any bind beyond loopback (reverse proxy, multi-host) adds request throttling before exposure. v4's control token gates *who* may post; throttling gates *how fast* — still absent by design, trigger recorded.
- **Guide line 152 corrected** — the target-resource claim aligned with line 98 and the wire (`person-api`, no path suffix).

## Capabilities

### Modified Capabilities

- `incident-dashboard`:
  - **Dashboard data endpoint** (MODIFIED) — light poll payload (no `raw_log`), roi-null handling unchanged, raw log served on demand

### New Requirements

- `incident-dashboard`: **Raw-log retention** — the opt-in expiry contract for heavyweight evidence text

## Impact

- Code: `apps/openwindow` only — `incidents/views.py` (payload trim, narrowed queryset, evidence endpoint), `incidents/management/commands/prune_raw_logs.py` (new), `config` settings knob, `templates/incidents/dashboard.html` (lazy evidence fetch on details toggle), two payload-shape tests rewritten (`test_data_endpoint.py:79`, `test_dashboard.py:428` — the template-accessor test's contract changes: server paint and JS renderer no longer read identical key sets), `apps/openwindow/README.md` (retention + throttle-trigger notes), `USER_GUIDE.md:152`.
- No migration — no schema change. No service behavior change on the ingest or status paths.
- Guide accuracy: the poll-JSON walkthrough (lines 100-106) stays valid — it never listed `raw_log`; only line 152's target-resource format changes.
- Behavior change: `/dashboard/data/` rows carry no `raw_log` (fetched on demand); `prune_raw_logs` exists and is inert until configured.