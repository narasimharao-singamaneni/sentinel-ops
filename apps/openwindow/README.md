# OpenWindow — Incident Dashboard & Approval Queue

OpenWindow is the human surface of the Sentinel-Ops stack: a Django app that
stores the incidents AI Ops Sentinel reports, renders them on a live dashboard,
and hosts the **approval queue** — the sole decision surface for Sentinel's
human-in-the-loop (HITL) remediations. Sentinel (`127.0.0.1:8001`) is the RCA
engine; OpenWindow (`127.0.0.1:8003`) is where an operator sees an incident,
reads its citations and dry-run payload, and approves, rejects, acknowledges,
reconciles, or retries it.

The browser never talks to Sentinel directly. Every dashboard action is
proxied **server-side** by OpenWindow (via `httpx`) to Sentinel's v2 API, so
the page stays same-origin and the decision audit lives in Sentinel's durable
`approval_requests` / `operations` rows.

---

## What it does

- **Stores incidents** reported by Sentinel (`POST /api/v1/incidents`), with
  10-minute duplicate suppression per `(root_cause, target_resource)` — every
  absorbed duplicate is recorded in the append-only `DuplicateHit` ledger.
- **Dashboard** (`/dashboard/`) listing each incident with its citations,
  dry-run payload, and time-saved card, polling `/dashboard/data/` on a 10s
  cadence.
- **Approval queue** (`/dashboard/approvals/`) — the pending decisions, fed by
  Sentinel's `GET /api/v1/approvals?status=PENDING`. This is the only place a
  remediation is approved or rejected.
- **Decision history**, **reconciliation queue**, and **execution history**
  views, each fed by a Sentinel endpoint.
- **Guarded status write-back**: after an approved action executes, Sentinel's
  graph writes the incident to `EXECUTED` through
  `POST /api/v1/incidents/{id}/status` — the only legal status transition the
  route accepts.

The v1 approve view is **retired**: the incident list is read-only, and the
approval queue (thread-keyed, Sentinel-fed) is the sole decision surface.

---

## Endpoints

### Dashboard (GET)

| Path | Purpose |
|---|---|
| `/health/` | Readiness probe |
| `/dashboard/` | The incident dashboard |
| `/dashboard/data/` | Polling feed (`{counts, totals, incidents}`) — light rows; the heavyweight `raw_log` is not on this wire (v8) |
| `/dashboard/incidents/<id>/raw-log/` | One incident's raw log on demand (`{"raw_log": ...}`; `null` when absent or pruned) — fetched when an operator opens a row's evidence details |
| `/dashboard/approvals/` | Approval queue feed (pending decisions) |
| `/dashboard/decisions/` | Decision history feed (settled approvals) |
| `/dashboard/operations/` | Reconciliation queue feed |
| `/dashboard/operations/history/` | Execution history feed (every operation) |

### Proxy actions (POST) — server-side to Sentinel

| Path | Proxies to |
|---|---|
| `/dashboard/approvals/<thread_id>/decision/` | `POST {sentinel}/api/v1/execute` (approve/reject) |
| `/dashboard/approvals/<thread_id>/acknowledge/` | `POST {sentinel}/api/v1/approvals/{thread_id}/acknowledge` |
| `/dashboard/operations/reconcile/` | `POST {sentinel}/api/v1/operations/{id}/reconcile` |
| `/dashboard/operations/retry/` | `POST {sentinel}/api/v1/operations/{id}/retry` |

The decision proxy builds the v2 body `{thread_id, approved, approved_by,
note}` server-side; decision POSTs always answer 200 JSON with `{ok, status,
message}` (an unreachable or refused Sentinel rides the 200 as mapped plain
text — only a schema-invalid body gets 400).

### Incident API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/incidents` | Ingest an incident (Sentinel → OpenWindow) |
| `POST` | `/api/v1/incidents/<id>/roi` | Write back the measured ROI |
| `POST` | `/api/v1/incidents/<id>/status` | Guarded status write — Sentinel's execute node is the sole writer; only `{"status": "EXECUTED"}` is legal |

### Ingest surface posture (throttling trigger)

The ingest surface is **unthrottled by design** on this stack's deployment
shape: loopback, single operator. v4's control token gates **who** may post;
throttling would gate **how fast** — and on a loopback single-operator stack
there is no untrusted caller to gate speed against. The trigger to add request
throttling is **any bind beyond loopback** — a reverse proxy, a container port
exposure, a multi-host deployment: add request throttling to the ingest routes
**before** exposing them. Until that trigger fires, no throttle exists; the
absence is the documented posture, not an oversight.

---

## Incident model

`Incident` (`openwindow/incidents/models.py`) carries `root_cause`,
`confidence`, `citations`, `dry_run_payload`, `target_resource`, `raw_log`,
`roi`, and a `status` from:

| Status | Meaning |
|---|---|
| `NEW` | ingested, awaiting a decision |
| `EXECUTED` | the approved action ran (written by Sentinel's graph) |

Only statuses with real writers remain (v6): decisions live on Sentinel's
approval row, and suppressed duplicates are `DuplicateHit` ledger rows — one
per absorbed duplicate, referenced to the original incident (CASCADE) — not
incident states.

A composite index on `(target_resource, created_at)` narrows duplicate
suppression by target and window (`root_cause` stays an unbounded text
column, compared by equality — no btree entry over it); a second index on
`(status, created_at)` serves the dashboard.

### Raw-log retention (opt-in)

The raw log is the incident's supporting text — the incident itself
(status, ROI, citations, dry-run payload, policy fields) is the operational
record and never expires. `prune_raw_logs` NULLs the raw log of incidents
older than a window; the incidents and every other evidence field survive:

```sh
uv run python manage.py prune_raw_logs --days 30
```

Retention is **off by default and always explicit operator intent** — pruning
destroys evidence, an irreversible act. With no `--days` flag and no
`OPENWINDOW_RAW_LOG_RETENTION_DAYS` setting, the command is inert: it reports
"retention not configured" and exits 0. There is no built-in sweep;
automation is a documented cron/launchd wrapper around the command (e.g. a
weekly job running `prune_raw_logs` with the window the operator chose). A
pruned incident's evidence opens with an honest empty state — the raw-log
endpoint answers `{"raw_log": null}`.

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| `SENTINEL_URL` | `http://127.0.0.1:8001` | Sentinel base URL every proxy posts to |
| `SENTINEL_TIMEOUT` | `5.0` | Server-side timeout for every Sentinel call the proxies make (seconds) |
| `DJANGO_SETTINGS_MODULE` | — | `openwindow.config.django_settings` |
| `DJANGO_DEBUG` | `false` | Django debug flag |
| `DJANGO_ALLOWED_HOSTS` | — | Comma-separated allowed hosts |
| `DJANGO_DB_URL` | _(unset)_ | `postgres://...` URL to use PostgreSQL; unset = SQLite |
| `DJANGO_DB` | `db.sqlite3` | SQLite file path (when `DJANGO_DB_URL` is unset) |
| `OPENWINDOW_RAW_LOG_RETENTION_DAYS` | _(unset)_ | Default retention window (days) for `manage.py prune_raw_logs`; unset with no `--days` flag leaves the command inert. A malformed value fails loudly at settings import |

`SENTINEL_HTTP_TRANSPORT` is a settings-level test seam (D12): tests inject an
`httpx.MockTransport` via `@override_settings`; production leaves it `None`
(real transport). It is never set in normal operation.

---

## Running

OpenWindow binds loopback (`127.0.0.1:8003`). The stack launch script
(`./scripts/launch_sentinel_ops.sh` from the repo root) starts it with its
Django settings and waits for `GET /health/` before declaring the stack ready;
`./scripts/kill_sentinel_ops.sh` stops it.

To run the dashboard server manually:

```sh
cd apps/openwindow
DJANGO_DEBUG=true DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost \
  uv run python manage.py runserver 127.0.0.1:8003 --noreload
```

Migrations use the shared repo `uv` environment:

```sh
cd apps/openwindow
uv run python manage.py migrate
```

The `openwindow` package is installed into the shared repo env by `uv sync`
(the root `pyproject.toml` discovers it from `apps/openwindow`).