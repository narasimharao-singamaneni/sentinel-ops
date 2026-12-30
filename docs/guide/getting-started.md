# Getting Started

Run the sentinel-ops stack locally: three real services, real PostgreSQL, real LLM. No mocks, no Docker, uv only.

For the repo-level design, see [docs/dev/architecture.md](../dev/architecture.md). For driving the system once it's up (fault scenarios, approvals, ROI), see [USER_GUIDE.md](../../USER_GUIDE.md). Per-script details: [Operations Scripts Reference](../reference/scripts-and-operations.md).

## Prerequisites

| Requirement | Detail |
|---|---|
| Python | 3.12 (`.python-version` contains `3.12`; `pyproject.toml` requires `>=3.12`) |
| uv | The only package manager; one shared `.venv` at the repo root |
| PostgreSQL | `localhost:5432` with a `person_api` database and `workers` table (reference setup: Homebrew `postgresql@16`) |
| LLM server | OpenAI-compatible server at `http://127.0.0.1:8000/v1` serving the model Sentinel pins — `Qwen4-35B-A3B-oQ4e-mtp` by default (single source: `services/aiops-sentinel/aiops_sentinel/config.py`'s `QWEN_MODEL`). Override with `SENTINEL_QWEN_MODEL`. Sentinel refuses to boot if the configured model isn't served. |

## Environment setup

From the repo root, one environment for all five test suites:

```sh
uv sync --all-packages
```

The root `pyproject.toml` declares the langgraph/mcp pins in the `sentinel-v2` dependency group and sets `default-groups = ["sentinel-v2"]`, so plain `uv sync` also installs them; `--all-packages` is the form the scripts themselves use and recommend.

## Launch the stack

```sh
scripts/launch_sentinel_ops.sh
```

What the script does, step by step (all excerpts from `scripts/launch_sentinel_ops.sh`):

1. **Check the venv, then generate a shared control-plane secret.** Generated per launch unless you already set `SENTINEL_CONTROL_TOKEN`; exported so all three services inherit it via the environment — never printed, never on a command line:

   ```sh
   if [ -z "${SENTINEL_CONTROL_TOKEN:-}" ]; then
     SENTINEL_CONTROL_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')"
   fi
   export SENTINEL_CONTROL_TOKEN
   ```

   (lines 21–24)

2. **Apply openwindow migrations first**, so a fresh checkout with no database boots to a working dashboard. A migrate error aborts the launch:

   ```sh
   echo "openwindow: applying migrations (manage.py migrate --noinput)..."
   if ! (cd "$ROOT/apps/openwindow" && "$PY" manage.py migrate --noinput); then
     echo "error: openwindow migrations failed — launch aborted; fix the error above and re-run" >&2
     exit 1
   fi
   ```

   (lines 32–36)

3. **Start person-api on :8002**, then **sentinel on :8001**, then **openwindow on :8003** — sequentially, each gated on its health endpoint. The three `start_service` calls:

   ```sh
   start_service person-api 8002 "http://127.0.0.1:8002/health" "services/person-api" \
     env DATABASE_URL="postgresql+asyncpg://localhost:5432/person_api" \
         SENTINEL_URL="http://127.0.0.1:8001" \
         OTEL_TEST_MODE="1" \
         "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8002

   # D1: sentinel takes NO explicit env vars — aiops_sentinel.config.Settings
   # defaults win (model id, base URL, URLs). Operators override per-knob with
   # SENTINEL_* vars, e.g. SENTINEL_QWEN_MODEL=... The one var that rides by
   # INHERITANCE is SENTINEL_CONTROL_TOKEN (exported above — its settings read
   # it under the SENTINEL_ prefix); it never appears in this command line.
   start_service sentinel 8001 "http://127.0.0.1:8001/health" "services/aiops-sentinel" \
     env "$PY" -m uvicorn aiops_sentinel.api:app --host 127.0.0.1 --port 8001

   start_service openwindow 8003 "http://127.0.0.1:8003/health/" "apps/openwindow" \
     env DJANGO_SETTINGS_MODULE="openwindow.config.django_settings" \
         DJANGO_DEBUG="true" \
         DJANGO_ALLOWED_HOSTS="127.0.0.1,localhost" \
         "$PY" manage.py runserver 127.0.0.1:8003 --noreload
   ```

   (lines 157–175)

   Notes on each service:

   - **person-api (:8002)** gets its Postgres DSN, `SENTINEL_URL` (arms the 5xx-only error reporter), and `OTEL_TEST_MODE=1` (mounts the `/test/*` fault-injection routes).
   - **sentinel (:8001)** takes no explicit env vars — `Settings` defaults win. At startup it runs its model preflight and builds the RAG index. Override knobs with `SENTINEL_*` vars, e.g. `SENTINEL_QWEN_MODEL="<your model id>" scripts/launch_sentinel_ops.sh`.
   - **openwindow (:8003)** runs with Django debug settings; defaults to local SQLite, set `DJANGO_DB_URL` for Postgres.

4. **Readiness + port-ownership checks.** Each service polls its health URL for up to 30 seconds (`READY_TIMEOUT=30`):

   ```sh
   wait_ready() {
     local name="$1" url="$2"
     local deadline=$(( $(date +%s) + READY_TIMEOUT ))
     while [ "$(date +%s)" -lt "$deadline" ]; do
       if curl -sf -m 2 "$url" > /dev/null 2>&1; then
         return 0
       fi
       sleep 0.5
     done
     return 1
   }
   ```

   (lines 108–118)

   A port that's already occupied is only accepted when the holder answers that service's expected health endpoint; anything else aborts the launch. On any failure, the launcher rolls back exactly the services this run started, prints the last 20 log lines, and exits non-zero — the "stack running" banner is never reached on a partial failure.

```mermaid
flowchart TD
  A["Generate / inherit SENTINEL_CONTROL_TOKEN"] --> B["openwindow migrations<br/>(manage.py migrate --noinput)"]
  B -->|migration fails| X["abort, exit 1"]
  B --> C["person-api :8002<br/>uvicorn app.main:app"]
  C -->|GET /health ready| D["sentinel :8001<br/>uvicorn aiops_sentinel.api:app"]
  D -->|GET /health ready| E["openwindow :8003<br/>manage.py runserver"]
  E -->|GET /health/ ready| F["Banner: stack running"]
  C -->|not ready / port hostile| R["Rollback this run's services, exit 1"]
  D -->|not ready / port hostile| R
  E -->|not ready / port hostile| R
```

On success, logs and pids land in `/tmp/sentinel-ops/`:

```text
/tmp/sentinel-ops/
  person-api.log  person-api.pid
  sentinel.log    sentinel.pid
  openwindow.log  openwindow.pid
```

Verify health yourself:

```sh
curl -s http://127.0.0.1:8002/health     # person-api
curl -s http://127.0.0.1:8001/health     # sentinel
curl -s http://127.0.0.1:8003/health/    # openwindow (note the trailing slash)
```

Open the dashboard: `http://127.0.0.1:8003/dashboard/`.

Stop everything with:

```sh
scripts/kill_sentinel_ops.sh
```

## Verify the LLM

Before trusting demos or recording anything, probe the live output boundary (after the stack has been up once so the RAG index exists):

```sh
uv run python scripts/check_llm.py
```

This exercises the production RCA path — in-band schema delivery, raw-JSON extraction, placeholder guards, and real citation validation against a read-only open of the live state DB — against a fixed synthetic 503 incident. Exit codes:

| Exit | Meaning | Operator response |
|---|---|---|
| 0 | Healthy — parseable, non-placeholder RCA with ≥1 verified chunk citation | Proceed |
| 1 | Server answered, boundary failed (unparseable, placeholder, no verified citation) | Boundary/model problem — do not demo |
| 2 | LLM server unreachable/timeout | Outage, not model failure — start/check the server at :8000 |
| 3 | Environment error — missing index/DB file, no runbook chunk, bad settings | Fix the environment (e.g. reindex) |

## Seed the worker dataset

The benchmark and several tests expect 200K workers in PostgreSQL. The loader wipes and reloads `workers` (50,000 active + 150,000 inactive), is idempotent, and self-checks its counts:

```sh
uv run python scripts/load_workers.py
```

Expected output ends with `total:    200000`. Non-zero exit means the post-load count self-check failed.

## Run the test gate

```sh
uv run python scripts/run_all_tests.py
```

Runs all five suites in order — person-api, aiops-sentinel, openwindow, chaos, integration — each with its own timeout budget and process-group isolation, after a `uv sync --all-packages` pre-flight. The integration suite spawns real services and needs the live LLM + PostgreSQL; it skips cleanly (naming the exact address) when they're absent. Exit 0 when everything passed or skipped, 1 on any suite failure. Suite inventory, the zero-mock rule, and per-suite detail: [architecture.md §9](../dev/architecture.md#9-testing-and-certification); full runner behavior: [Operations Scripts Reference](../reference/scripts-and-operations.md#run_all_testspy).

## Full certification

The end-gate for "this system is honest":

```sh
uv run python scripts/certify.py
```

Runs 12 sections (PREFLIGHT → TEST SUITES → DATASET LOAD → SLO → LIVE LOOP → EVIDENCE VS RCA → HITL PROOF → CITATION PROOF → MCP CONTRACT → RECONCILE PROOF → TIME SAVED → OVERALL VERDICT), writes `reports/certification-<ts>.md`, and exits with the verdict. It never silently passes: unreachable PostgreSQL or LLM means PREFLIGHT FAIL and immediate non-zero exit. Details: [Operations Scripts Reference](../reference/scripts-and-operations.md#certifypy).
