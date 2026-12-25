# Proposal

Part of the v2+v3 code-review remediation series (C1 + M1–M9). This change carries **ingest integrity**: M4 (dead status paths feeding the dashboard's truthfulness claims), M5 (over-length ingest fields → unhandled 500 on Postgres), and M9's dedup race (concurrent identical ingests both pass the guard). M9's remaining halves — poll payload trim, raw_log retention, the rate-limit trigger — ride in v8. openwindow-only footprint. Commits are user-owned: the operator commits after implementation and testing; the agent never runs `git commit`/`git push`.

## Why

**M4 — dead status paths feed the dashboard's own truthfulness claims (v3's thesis).** A grep of `views.py` is decisive: only `NEW` (ingest, :88) and `EXECUTED` (:294, Sentinel's guarded status route) are ever written. Nothing writes `APPROVED` or `DUPLICATE_IGNORED` — the duplicate branch returns the string in JSON and stores no row (:67-80). Consequences, all verified: the "Approved" and "Duplicates" KPI chips (`views.py:150-152` → `dashboard.html:436-438`) are permanently 0; the 409 guard "Duplicate-ignored incidents are never executed" (`views.py:283-291`) is unreachable — no row can hold that status; `README.md:87` documents `APPROVED` as if something writes it; the `NEW | APPROVED -> EXECUTED` comments describe a source state no writer produces; `dashboard.html:996-997` carries a dead `APPROVED` filter branch; and tests fabricate these statuses manually (`tests/test_dashboard.py:509, :529`), masking the gap. v3 exists to make the Control Desk truthful — these are load-bearing lies in exactly the place the change promised honesty.

**M5 — over-length fields 500 on Postgres only.** `views.py:52-53` checks non-empty string; `models.py:46-49` declares `target_resource = CharField(max_length=255)` and `:63-64` `policy_mode = CharField(max_length=20)`; `policy_mode` is stored raw by design (`views.py:92-98`). On Postgres a 256-char `target_resource` or 21-char `policy_mode` raises `StringDataRightTruncation` → unhandled → 500. SQLite enforces no length, so the same payload succeeds in dev and 500s in prod — divergent behavior on the ingest endpoint. Related, unverified (no Postgres run performed): the non-unique btree index `idx_inc_dedup` — a composite over the unbounded `TextField` `root_cause` plus `target_resource` (`models.py:88`) — can exceed Postgres's ~2,704-byte btree entry limit, failing the INSERT itself.

**M9 (dedup race half) — the guard is racy in both directions.** The 10-minute dedup guard (`views.py:55-65`) is an exact-match SELECT-then-create with no transaction, no `select_for_update`, no unique constraint: two concurrent identical ingests both pass → two rows (the rca-pipeline spec's "exactly one incident" scenario fails); conversely two genuinely different incidents with byte-identical LLM RCA text within 10 minutes are silently absorbed — no row, recurrence invisible. Absorption itself is by design (the USER_GUIDE documents it: "expect one incident for the storm, not one per 503"); what is missing is the record that makes it countable.

## What Changes

- **Delete the dead paths, don't write them.** `APPROVED` and `DUPLICATE_IGNORED` leave the status enum (only `NEW` and `EXECUTED` have writers, and v2's frozen contract keeps the incident table read-only — decisions live on Sentinel's approval row and operation record). The Approved KPI chip, the unreachable 409 guard, the dead `APPROVED` filter branch, the README rows, and the tests that fabricate the statuses all go with them.
- **New `DuplicateHit` ledger** — append-only, one row per absorbed duplicate, referencing the original incident. The Duplicates KPI counts the ledger: absorption becomes a visible, countable fact instead of a silent disappearance. Marker Incident rows were rejected: they would hijack the dedup lookup (the guard's own SELECT would match the marker) and break the "exactly one incident" scenario.
- **Ingest length validation** — `target_resource` over 255 or `policy_mode` over 20 → 400 naming the field, never a 500, on every engine. Limits are read from the model's field metadata so view and schema cannot diverge.
- **Dedup index reshape** — drop the composite `(root_cause, target_resource)` btree, add `(target_resource, created_at)`. `root_cause` stays unbounded (TEXT — no DB limit, no btree entry); the equality comparison runs over rows narrowed by target and window. A root_cause length cap was rejected: a 400 refusal would lose legitimate long RCA incidents — worse than the unverified edge it guards.
- **Atomic dedup guard** — the check-and-create runs inside `transaction.atomic()` under an in-process lock, serialized per ingest. Every real deployment is single-process (`runserver --noreload`; the harness too), so this closes the race where it exists, on both engines. Trigger documented: a multi-worker openwindow deployment moves to DB-level serialization.

## Capabilities

### Modified Capabilities

- `incident-dashboard`:
  - **Ingest response contract** (MODIFIED) — length validation, atomic dedup, ledger-recording suppression, no phantom status in the duplicate response
  - **Summary counts** (MODIFIED, stacks on v3's text) — approved chip deleted; duplicates counts the ledger
  - **Dark Control Desk theme** (MODIFIED, stacks on v3's delta) — KPI card list corrected; fully validates only after v3 archives

### New Requirements

- `incident-dashboard`: **Duplicate-hit ledger** — the append-only record of suppressed duplicates

## Impact

- Code: `apps/openwindow` only — `incidents/models.py` (enum trim, new model, index swap), `incidents/views.py` (validation, atomic guard, ledger write, `_counts`), `templates/incidents/dashboard.html` (chip + filter branch), one migration, `apps/openwindow/README.md` row, tests.
- Spec stacking: v6's deltas are written against v3's delta texts; the Dark-theme MODIFY validates fully only after `sentinel-ops-v3` is archived. v3's code is already in the working tree (uncommitted), so v6's implementation stacks on it directly.
- Behavior change: over-length payloads get 400 instead of 500-on-Postgres; concurrent identical ingests yield one incident + one ledger hit; the dashboard loses two permanently-zero chips and gains a truthful duplicates count.