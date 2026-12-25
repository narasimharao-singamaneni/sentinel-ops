# Design

## Context

Part of the v2+v3 remediation series; carries M4, M5, and M9's dedup race. v3's thesis is that the Control Desk tells the truth about what happened. M4 is the sharpest violation of that thesis inside openwindow itself: KPI chips, guards, README rows, and tests that describe statuses nothing ever writes. The fix has to choose between writing the missing statuses and deleting the fictions — and the choice is constrained by v2's frozen contract (the incident table is read-only; Sentinel's guarded status route is the single writer).

Verified engine facts that shape the design: the dev launcher gives openwindow **no** `DJANGO_DB_URL` — it runs on **SQLite** (`django_settings.py:45-48` fallback), while the live harness mandates a fresh temporary **PostgreSQL** database per session. Any fix must behave identically on both. `idx_inc_dedup` is a composite btree over `(root_cause, target_resource)` with `root_cause` an unbounded `TextField`; `policy_reason` and `raw_log` are also TextFields — only `target_resource` (255) and `policy_mode` (20) carry DB-enforced limits.

## Goals / Non-Goals

Goals:
- Every dashboard number counts something real: no chip is permanently 0 by construction.
- The ingest endpoint returns 4xx, never 500, for payloads the schema cannot store — on every engine.
- Concurrent identical ingests yield exactly one incident (the rca-pipeline spec's "exactly one incident" scenario holds under concurrency).
- Suppressed duplicates are recorded, countable, and visible.

Non-Goals:
- No change to dedup semantics — exact `(root_cause, target_resource)` match within the 10-minute window stays; absorption is by design (the USER_GUIDE documents storm coalescing).
- No rate limiting (M9's other half — v8 carries the trigger documentation).
- No raw_log retention or poll-payload trim (v8).
- No incident deletion/retention mechanism — the ledger's referent never disappears in scope.

## Decisions

### D1 — Delete the dead statuses; do not write them

`APPROVED` and `DUPLICATE_IGNORED` leave `Incident.Status`. Only `NEW` (ingest) and `EXECUTED` (Sentinel's guarded status route) have writers, and v2's frozen contract makes the approval queue the sole decision surface with the incident table strictly read-only — openwindow has no legitimate writer for either status. Writing `APPROVED` would create a second writer of incident truth, competing with the operation record; the review's "either write the statuses" branch is rejected on contract grounds, not effort. Out go with them: the Approved KPI chip, the unreachable 409 guard (`views.py:283-291`), the dead `APPROVED` pending-tab filter branch (`dashboard.html:996-997`), the `NEW | APPROVED -> EXECUTED` comments, the `README.md:87` row, and the tests that fabricate the statuses (`test_dashboard.py:509, :529` — rewritten against the ledger instead). The enum trim generates a choices-only migration; no row can hold either status (verified: nothing writes them), so no data migration.

### D2 — A separate `DuplicateHit` ledger, never marker Incident rows

New model: `DuplicateHit(id, incident FK → Incident (CASCADE), created_at)`, append-only — one row per absorbed duplicate, written in the duplicate branch before the response. The Duplicates KPI counts `DuplicateHit.objects.count()` — absorption events, not incident rows (duplicates create no incident rows, which is exactly why the old chip lied). **Marker Incident rows rejected:** the dedup guard's own SELECT would match a marker row, chaining subsequent duplicates into it; `total` and per-status KPIs would inflate; the rca-pipeline "exactly one incident" scenario would break. The ledger keeps the incidents table pure and makes recurrence visible — two genuinely different incidents with byte-identical RCA text within 10 minutes still coalesce (by design), but the operator now sees the absorption count instead of a silent disappearance. CASCADE on the FK: the ledger describes absorbed duplicates *of* that incident; if the incident ever disappears, the entry has no referent (no incident deletion exists in scope — see Non-Goals).

### D3 — Atomic dedup: in-process serialization, with a documented multi-worker trigger

The guard runs inside `transaction.atomic()` under a module-level `threading.Lock` held across check-and-create. The lock spans **local DB work only** — the check, the create, and the ledger append make no HTTP or external calls (the ingest path makes none today); any collaborator that adds an outbound call must move it outside the lock or redesign the serialization. Justification, in order: every real deployment is single-process (the launcher runs `runserver --noreload`; the harness runs the same), ingest is low-volume (the reporter posts per error; even a 503-storm means dozens of concurrent posts, each a fast insert — a global lock's cost is negligible), and the fix is engine-agnostic (SQLite and Postgres alike). **`select_for_update` rejected:** it locks rows the SELECT returns, and the race is two concurrent SELECTs that both return *nothing* — locking an empty set locks nothing. **Unique-constraint schemes rejected for day one:** a rolling 10-minute window cannot be expressed as a static constraint without a bucket column that misses boundary-crossing pairs. **Trigger:** when openwindow ever runs multi-worker (gunicorn/uwsgi pool), the lock no longer serializes across processes — move to DB-level serialization (Postgres advisory xact lock keyed on a hash of `(root_cause, target_resource)`; SQLite gains full-DB write serialization anyway). Recorded here so the swap is a plan, not a discovery.

### D4 — Length validation reads the schema, never a mirror

The view validates `target_resource` and `policy_mode` against the model's declared `max_length` — read from `Incident._meta.get_field(...)` so view and schema cannot diverge. Over-length → 400 naming the field (same shape as the existing type/range 400s), never a 500, on every engine. `policy_mode` keeps its raw-passthrough contract (v3): the check is length-only, not value-only — an unknown-but-short mode is still data, not an ingest failure.

### D5 — Reshape the dedup index instead of capping root_cause

Drop `idx_inc_dedup` `(root_cause, target_resource)`; add `(target_resource, created_at)`. The dedup query narrows by target and window via the new index, then compares `root_cause` by equality over the (few) matching rows — no btree entry over unbounded text, so the ~2,704-byte Postgres limit (unverified, flagged in the review) cannot be hit; `root_cause` stays a TEXT column with no DB limit. **Cap rejected:** capping `root_cause` at ingest would answer a legitimate 2,000-char LLM RCA with a 400 — losing the incident entirely, a worse failure than the edge case; and a character cap cannot guarantee the byte limit under multi-byte UTF-8 anyway. The index reshape removes the failure mode with no semantic cost.

```mermaid
flowchart TD
  POST["POST /api/v1/incidents"] --> VAL{"Length validation<br/>target_resource ≤ 255<br/>policy_mode ≤ 20<br/>(read from model meta)"}
  VAL -->|"over-length"| E400["400 naming the field<br/>(never a 500, any engine)"]
  VAL -->|ok| LOCK["transaction.atomic()<br/>+ in-process lock<br/>(D3)"]
  LOCK --> LOOKUP{"Existing incident?<br/>(root_cause, target_resource,<br/>10-min window)"}
  LOOKUP -->|match| HIT["Append DuplicateHit row<br/>(ledger — D2)"]
  HIT --> RESP1["201: existing id,<br/>created_at, duplicate: true<br/>no phantom status"]
  LOOKUP -->|none| CREATE["Create Incident (NEW)"]
  CREATE --> RESP2["201: new id,<br/>created_at, duplicate: false"]
```

## Risks / Trade-offs

- **Enum trim touches a choices migration** — safe because nothing ever wrote the removed statuses (verified by grep); a deployment with hand-inserted rows holding them would keep the string in the column but lose the enum — documented, not defended against (no such writer exists).
- **In-process lock is per-process** — correct for every current deployment; the multi-worker trigger (D3) is the escape hatch, recorded so it is a plan rather than a discovery.
- **Index reshape slightly slows dedup lookups** — equality on `root_cause` now runs over target+window-narrowed rows instead of an index seek; at dashboard scale (hundreds to thousands of incidents) this is invisible, and the 500-class failure mode is gone.
- **The Dark-theme delta validates only after v3 archives** — v6's spec file carries the MODIFY against v3's text; `openspec validate` on v6 alone will flag the unknown requirement until v3 archives. Expected, noted in tasks.

## Migration Plan

One migration: enum choices trim (no data change), `DuplicateHit` table creation, index swap (drop `idx_inc_dedup`, add `(target_resource, created_at)`). The launcher runs migrations before serving (v3's D7 pattern); existing dev databases migrate in place. No destructive step — no status value is ever rewritten because none exists.

## Open Questions

None — the write-vs-delete question (D1) is settled by v2's frozen contract; the race primitive (D3) is settled by the single-process deployment fact.

## Testing strategy

- **Validation (M5):** over-length `target_resource` (256 chars) and `policy_mode` (21 chars) → 400 naming the field on both engines (the suite's Postgres harness makes the divergent-500 regression detectable); valid payloads unchanged.
- **Ledger (M4):** a suppressed duplicate appends exactly one `DuplicateHit` referencing the original; the Duplicates KPI equals the ledger count; a second absorption increments it; no marker incident rows exist (`Incident.objects.count()` unchanged by suppression).
- **Race (M9):** concurrent identical ingests (threads posting the same payload at once) yield exactly one incident row and one ledger hit — the "exactly one incident" scenario under concurrency.
- **Dead-path deletion (M4):** no test fabricates `APPROVED`/`DUPLICATE_IGNORED`; the old fabricated tests are rewritten against the ledger; the 409 guard test is deleted with the guard; README row updated.
- **Dashboard:** KPI chips render total/new/executed/duplicates from real writers; no permanently-zero chip remains by construction.
- Full battery: `uv run pytest tests/ -q` from apps/openwindow, then `uv run python scripts/run_all_tests.py` exit 0.