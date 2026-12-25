# Design

## Context

Part of the v2+v3 remediation series; carries M9's poll-trim and retention halves, the rate-limit trigger documentation, and the one carried guide flag. v3's thesis is truthfulness; M9's storage half is its material reflection — the dashboard re-delivering evidence text every 10 seconds per tab, and evidence text that never expires.

Verified facts shaping the design:

- **The poll renderer reads `raw_log` from the payload** (`dashboard.html:646`), so the field cannot simply be dropped — the re-rendered rows would lose the evidence. The feasible boundary is a two-tier payload: light poll + on-demand evidence fetch.
- **`raw_log` is the only heavy field.** Upstream-capped at 8KB per row (state-schema cap, nodes.py:131-134 comment); `citations`, `dry_run_payload`, `policy_reason`, `root_cause` are small and render inline in the row or its details.
- **The guide's JSON-row walkthrough (USER_GUIDE:100-106) documents root_cause, confidence, citations, policy_mode/policy_reason, dry_run_payload, roi — and never `raw_log`.** Trimming only `raw_log` keeps every documented guide field on the poll; trimming citations or dry_run would invalidate the walkthrough and expand scope beyond the carried flag.
- **The initial server-side render keeps `raw_log`** (`_incident_row.html:35`) — a one-time page cost, template untouched.
- **Retention exists nowhere**: `raw_log` is an unbounded `TextField` (models.py:50-53), zero retention matches in openwindow.
- **The stack is loopback-only, single-operator**: the launcher binds 127.0.0.1 on all three services; zero throttle matches repo-wide.
- **Test blast radius**: two unit tests assert `raw_log` in the poll payload (`test_data_endpoint.py:79`, `test_dashboard.py:428` — the latter's contract is "server paint and JS poll renderer read the same keys", which this change deliberately splits). Integration tests poll `/dashboard/data/` for id/roi/status only — unaffected.

## Goals / Non-Goals

Goals:
- The poll payload carries what the dashboard needs to stay current — counts, rows, light fields — and nothing heavier.
- Evidence (`raw_log`) stays reachable on demand, behind the same collapsed details block the operator opens today.
- Heavyweight evidence text has an opt-in expiry path; the default is inert (no evidence is ever destroyed without operator action).
- The rate-limit posture is documented with a concrete trigger, not silently absent.
- The guide's target-resource claims match the wire.

Non-Goals:
- No rate limiting (trigger documented instead — loopback single-operator stack).
- No delta/incremental polling (no `updated_at`, no client watermark) — disproportionate at current scale; trigger recorded below.
- No retention for citations or dry-run payloads — small, decision-relevant, and the guide's evidence surface.
- No change to the initial server-side render, the poll cadence (`POLL_MS`), or the ingest/status contracts.
- No schema migration.

## Decisions

### D1 — Two-tier payload: light poll + on-demand raw log

`/dashboard/data/` drops `raw_log` from `_incidents_payload` and narrows the queryset (`.only(...)` over the light fields) so the heavy column is never loaded from the DB for the poll. New read-only endpoint `GET /dashboard/incidents/<pk>/raw-log/` returns `{"raw_log": ...}` (404 on unknown id, `require_GET`). The dashboard JS fetches it lazily when the operator opens a row's evidence details (`<details class="citations">` toggle hook, cached per `data-id`); the initial server-side render keeps `raw_log` inline (one-time cost, `_incident_row.html` untouched).

**Null raw log is an honest empty state:** a pruned or never-present log is returned as `{"raw_log": null}` — the renderer treats null exactly as today's falsy handling (no `<pre>` block), so a pruned incident's evidence opens with an empty state, never "undefined" or a crash. The DB cannot distinguish pruned from never-present (both NULL), and the renderer makes no claim about which it is.

**Why only `raw_log` is trimmed:** it is the only field with an 8KB-per-row ceiling (everything else is bounded and small), it is the only heavy field, and — decisively for scope — it is the only poll field the guide's JSON-row walkthrough does not document. Trimming citations or dry_run would break the guide walkthrough and pull a second guide fix into scope; the carried flag is line 152 only.

**Alternatives rejected:** drop `raw_log` without an on-demand path — the evidence surface silently loses raw log after the first poll re-render; delta polling — needs an `updated_at` column, client watermarks, and merge logic in the JS, for a loopback stack with one or two tabs; windowing (newest-N rows) — semantically wrong: older rows would vanish from the re-rendered table, and EXECUTED transitions on old rows would stop appearing.

**The template-accessor test's contract changes deliberately:** `test_payload_keys_match_template_accessors` ("server paint and JS poll renderer read the same keys") is rewritten — the wire carries the light key set; `raw_log` is verified through the evidence endpoint instead. The test encoded the old coupling; the split is the fix.

### D2 — Retention is an opt-in management command, never an automatic sweep

`python manage.py prune_raw_logs [--days N]`: sets `raw_log = NULL` on incidents with `created_at` older than N days and a non-null `raw_log` (single `.filter(...).update(raw_log=None)` — engine-agnostic, SQLite and Postgres alike). Default N comes from `OPENWINDOW_RAW_LOG_RETENTION_DAYS`; unset with no `--days` → the command reports "retention not configured" and exits 0 (inert). It prints the pruned count. Incidents, citations, dry-run payloads, and policy fields are untouched — only the heavyweight evidence text expires, and the incident remains fully queryable.

**Why manual, not a sweep:** a background retention job on a single-operator local stack means scheduling machinery (cron/launchd wiring, failure monitoring) for a problem measured in months. The command is the escape hatch; automation is a documented wrapper (README note), not built-in. **Why off by default:** pruning destroys evidence — an irreversible act that must carry explicit operator intent (flag or knob), never a silent default. **Why NULL, not row deletion:** the incident is the operational record (status, roi, decision lineage); the raw log is supporting text. Deleting rows would break the dashboard's history and any external reference to the id.

### D3 — No throttle; documented trigger

The ingest surface stays unthrottled: loopback-only, single-operator, low-volume (the reporter posts per error; storms are manual chaos runs). A throttle today is ceremony with a maintenance cost. The artifact is a README note with the trigger spelled out: **any bind beyond loopback — reverse proxy, container port exposure, multi-host — adds request throttling before exposure.** Cross-reference: v4's control token gates *who* may post (authentication); throttling gates *how fast* (volume) — still absent by design, trigger recorded so the gap is a decision, not an oversight.

### D4 — Guide line 152: align with line 98 and the wire

Line 152's ``person-api:/api/v1/active/workers/<worker-id>`` contradicts line 98 (correct: "ingest posts the service as `target_resource` — no path suffix") and the code (nodes.py:282 pushes `state.incident.service`; the reporter posts `SERVICE_NAME = "person-api"`, error_reporter.py:30/:92 — no path suffix anywhere; the request path feeds the endpoint/fingerprint, not the target). Fix: state the target resource as `person-api` with the same no-path-suffix clarification line 98 uses. Tasks-only — the guide owns no spec requirement, and the poll-trim does not touch the walkthrough (its field list never included `raw_log`).

### Deferred (with triggers)

- **`_counts` query consolidation** — five `COUNT(*)` queries per poll render (views.py:150-152 region). Trigger: only if per-poll server cost is ever measured as a bottleneck — at dashboard scale it is invisible; a single conditional aggregation is the swap when needed.
- **Delta polling** — trigger: multi-tab or multi-operator usage making the light poll's per-tick cost material.
- **Automatic retention scheduling** — trigger: an operator runs the stack unattended long enough for manual pruning to be forgotten; then a cron/launchd wrapper around the command (documented path), not a built-in daemon.

```mermaid
sequenceDiagram
    participant T as Dashboard tab
    participant D as /dashboard/data/ (poll, 10s)
    participant E as /dashboard/incidents/<pk>/raw-log/
    participant DB as Database

    Note over T: initial page load — server render carries raw_log inline (unchanged)
    loop every 10s per open tab
        T->>D: GET (light payload)
        D->>DB: .only(light fields) — raw_log never loaded
        D-->>T: counts + totals + light rows
        Note over T: rows re-render from light fields;<br/>evidence details start collapsed
    end
    T->>E: operator opens evidence details → fetch (cached per row)
    E->>DB: single incident
    E-->>T: {"raw_log": ...} → fills the <pre>
```

## Risks / Trade-offs

- **Lazy evidence adds one request per details-open** — loopback-cheap, cached per row id for the session; the trade is every-poll re-delivery of a field most polls never display.
- **Pruning is irreversible** — mitigated by design: off by default, explicit opt-in only, incidents/roi/citations untouched, and the command prints what it did. An operator who sets 1 day accepts 1-day evidence expiry.
- **The payload-shape tests change contract** — deliberate (D1): the old test encoded "server paint and JS renderer read identical keys"; the split is the fix, and the rewrite keeps a real assertion (light keys on the wire + raw_log via the evidence endpoint) rather than deleting coverage.
- **No-JS degradation** — the initial server render still carries raw_log inline; without JS there is no poll and no lazy fetch, so the page shows the full first paint. Acceptable: the dashboard's refresh story is JS-polling already.

## Migration Plan

No schema, no migration. The poll trim and evidence endpoint land together (payload and renderer change in one step — no intermediate state where rows render without evidence access). The retention command ships inert; the knob is documented. The README notes and the guide line are doc-only edits.

## Open Questions

None — the trim boundary (D1) is settled by the guide's field list and the 8KB asymmetry; the retention shape (D2) by the irreversibility constraint.

## Testing strategy

- **Poll trim:** `/dashboard/data/` rows carry the light key set and no `raw_log` key; counts/totals/roi-null behavior unchanged (existing null-ROI scenarios re-run green); the narrowed queryset verified (no `raw_log` load on the poll path).
- **Evidence endpoint:** GET returns `{"raw_log": ...}` for a seeded incident; 404 on unknown id; GET-only (POST → 405); the dashboard's details-toggle fetch fills the raw-log block (template test or JS-behavior assertion per house pattern).
- **Retention command:** with `--days` set, eligible old rows' `raw_log` is NULL while incidents/citations/dry_run survive; non-eligible rows untouched; unset knob + no flag → inert exit 0 with a message; idempotent re-run.
- **Docs:** guide line 152 matches line 98's format claim; README carries the retention note and the throttle trigger.
- Full battery: `uv run pytest tests/ -q` from apps/openwindow, then `uv run python scripts/run_all_tests.py` exit 0.