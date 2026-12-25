# Tasks

## 1. Dead-path deletion (M4)

- [x] 1.1 Trim `Incident.Status` to `NEW` and `EXECUTED` (remove `APPROVED`, `DUPLICATE_IGNORED` — nothing writes them; v2's frozen contract keeps the incident table read-only and Sentinel's guarded status route the single writer); remove the unreachable 409 guard (`views.py:283-291`), the `NEW | APPROVED -> EXECUTED` comments, and the dead `APPROVED` pending-tab filter branch (`dashboard.html:996-997`); update the `README.md:87` status row to the two real statuses; before the choices migration, run a read-only dev-DB check (`Incident.objects.filter(status__in=["APPROVED", "DUPLICATE_IGNORED"]).count()` via `manage.py shell`) — informational only: choices carry no DB constraint, so the migration cannot fail on stray rows, and the check confirms the dashboard-truthfulness claim against the live dev database; verify: grep shows no reference to either removed status outside migrations (uv run pytest tests/ -q from apps/openwindow)

## 2. Duplicate-hit ledger (M4)

- [x] 2.1 Add the `DuplicateHit` model (`incident` FK → Incident, CASCADE; `created_at` auto) — append-only, one row per absorbed duplicate; migration carries the table creation plus the enum choices trim (no data change — no row can hold a removed status); verify: a suppressed duplicate appends exactly one ledger row referencing the original, and `Incident.objects.count()` is unchanged by suppression (uv run pytest tests/ -q from apps/openwindow)
- [x] 2.2 Rewire the duplicate branch (`views.py:67-80`): append the ledger row before responding; the response keeps `id` (existing), `created_at` (existing), `duplicate: true` and drops the phantom `"status": "DUPLICATE_IGNORED"` literal; `_counts` serves `duplicate` as the ledger row count and drops the `approved` chip key; `dashboard.html` KPI chips render total / new / executed / duplicates (ledger) — no permanently-zero chip remains; verify: two absorptions of one incident show duplicates 2 with the incident count unchanged, and the dashboard tests no longer fabricate statuses (`test_dashboard.py:509, :529` rewritten against the ledger) (uv run pytest tests/ -q from apps/openwindow)

## 3. Ingest validation + atomic dedup (M5, M9 race)

- [x] 3.1 Add length validation to ingest: `target_resource` over its declared max_length (255) or `policy_mode` over 20 → 400 naming the field, limits read from `Incident._meta.get_field(...)` (view and schema cannot diverge); `policy_mode` stays length-only (raw value passthrough preserved); verify: a 256-char target_resource and a 21-char policy_mode each return 400 on the suite's Postgres run — never a 500 — and valid payloads are unchanged (uv run pytest tests/ -q from apps/openwindow)
- [x] 3.2 Reshape the dedup index: drop `idx_inc_dedup` `(root_cause, target_resource)`, add `(target_resource, created_at)` — `root_cause` stays an unbounded TextField with no btree entry over it; verify: the dedup lookup still resolves matches correctly (unit + a Postgres-run test ingesting a long root_cause without index failure) (uv run pytest tests/ -q from apps/openwindow)
- [x] 3.3 Make the guard atomic: run the dedup check-and-create inside `transaction.atomic()` under a module-level `threading.Lock` (single-process serialization — every deployment runs `runserver --noreload`; multi-worker trigger documented in design D3); verify: concurrent identical ingests (threads posting the same payload simultaneously) yield exactly one incident row and one ledger hit (uv run pytest tests/ -q from apps/openwindow)

## 4. Integration

- [x] 4.1 Full battery green: `uv run pytest tests/ -q` from apps/openwindow, then `uv run python scripts/run_all_tests.py` (exit 0); manual walkthrough: storm the ingest endpoint, confirm one incident + a rising duplicates chip, and a long-root_cause Postgres ingest succeeding; walkthrough recorded in this change's log.md

## Workflow follow-up

- Spec stacking: v6's `Summary counts` and `Dark Control Desk theme` deltas are written against v3's delta texts — the Dark-theme MODIFY validates fully only after `sentinel-ops-v3` is archived; `openspec validate` on v6 alone will flag it until then (expected, not a defect). v6's code stacks on v3's uncommitted working-tree changes.
- Commits are user-owned: the operator commits this change after implementation and the full battery are green (the agent never runs `git commit`/`git push`). Archive `sentinel-ops-v6` only on explicit operator instruction, after v3.