# Sentinel-Ops — User Guide

How to run the system yourself and drive every loop in it: real fault → report → LLM root-cause → policy gate → dashboard with ROI → approval → real remediation → operation record. No mocks anywhere in this guide; every command below hits real HTTP, real PostgreSQL, and the real LLM at `127.0.0.1:8000`.

Reference for the architecture: `docs/dev/architecture.md` (topology, decisions, frozen contracts). Per-service detail lives in the READMEs (`README.md`, `services/aiops-sentinel/README.md`, `apps/openwindow/README.md`). This guide is operator-oriented: what to run, what to expect, and what to check afterwards.

## 0. What you're going to see

1. person-api (:8002) fails a request (504 or 503) against real PostgreSQL.
2. Its error reporter (5xx only) POSTs the event — with the real OTel trace id — to Sentinel `POST /api/v1/analyze` on :8001.
3. Sentinel's graph runs: correlate → structured-LLM RCA (root cause, confidence, verified citations) → policy gate. The gate decides one of three outcomes: **AUTO** (whitelisted low-risk action + confidence ≥ threshold + ≥1 verified runbook citation → executes inline, immediately), **APPROVAL_REQUIRED** (the graph pauses on an interrupt; a pending approval row waits in the queue with a 30-minute TTL), or **MANUAL_REVIEW** (the RCA proposed an action outside the remediation whitelist — typically `manual_review`, because the evidence didn't support a whitelisted action — or a fallback / zero-verified-citation fail-safe).
4. Sentinel ingests the incident into openwindow (:8003); the dashboard `http://127.0.0.1:8003/dashboard/` shows it within seconds (it polls every 10 s).
5. You decide the approval in the dashboard's approval queue (or via curl); Sentinel executes the real remediation through its MCP tool, writes a durable operation record + execution attempt, flips the incident to EXECUTED, and writes ROI back. Everything is listed at `GET /api/v1/operations` and `GET /api/v1/executions`.

## 1. Prerequisites

- `uv` installed; repo dependencies installed: `uv sync --all-packages` (repo root — one environment for all five suites; the langgraph/mcp pins ride in the `sentinel-v2` dependency group).
- PostgreSQL on `localhost:5432` (reference: Homebrew `postgresql@16`), with database `person_api` and a `workers` table. If you don't have the data yet:
  ```sh
  uv run python scripts/load_workers.py   # from repo root — wipes + loads 50,000 active / 150,000 inactive
  ```
  (Loader is idempotent; it only touches the `workers` table.)
- A real OpenAI-compatible LLM serving on `http://127.0.0.1:8000/v1` (reference key `1234`). Know the exact model id it advertises: `curl -s http://127.0.0.1:8000/v1/models -H "Authorization: Bearer 1234"`. Sentinel's configured default is `Qwen4-35B-A3B-oQ4e-mtp`; if your server serves something else, export `SENTINEL_QWEN_MODEL=<your model id>`. Sentinel's startup preflight refuses to boot when the configured model isn't served — a wrong pin is a loud startup failure, never a silent fallback.
- **Before any demo or recording**, run the live LLM output probe: `uv run python scripts/check_llm.py` (repo root, after the stack has been up once so the RAG index exists). It exercises the real RCA path end-to-end — in-band schema, raw-JSON extraction, citation validation — and exits 0 (healthy) / 1 (degenerate output — boundary failure) / 2 (server unreachable) / 3 (missing index or bad settings).

## 2. Fastest way to verify the whole loop (no manual setup)

```sh
cd integration && uv run pytest tests/ -v --tb=short
```

This spawns all three services itself, makes a **unique temporary openwindow database** in PostgreSQL (migrated, then dropped), runs the real fault→RCA→dashboard→approval loops, and tears everything down. Takes ~2 minutes. If deps are missing it skips cleanly and names the exact address (`localhost:5432`, `http://127.0.0.1:8000/v1`).

Everything below is the same loop, but with your hands on the wheel.

## 3. Starting the stack

**Fastest: the launch script** applies openwindow's migrations first (`manage.py migrate --noinput` against its configured database — idempotent, and a migrate error aborts the launch with a clear message, so a fresh checkout boots to a working dashboard instead of 500s), then starts all three services, waits for readiness, and writes logs + pids to `/tmp/sentinel-ops/`:

```sh
scripts/launch_sentinel_ops.sh    # stop with: scripts/kill_sentinel_ops.sh
```

It exports one thing: `SENTINEL_CONTROL_TOKEN` — the shared control-plane secret, generated per launch unless you already set it, inherited by all three services through the environment (never printed, never on a command line). Everything else rides `aiops_sentinel.config.Settings` defaults (the model id lives in exactly one place). Override per-knob with `SENTINEL_*` env vars:

```sh
SENTINEL_QWEN_MODEL="<your model id>" scripts/launch_sentinel_ops.sh
```

Note: person-api's fault-injection `/test/*` routes mount **only in test mode** — the launch script sets `OTEL_TEST_MODE=1` for person-api. If you launch person-api by hand (below), set it yourself or scenarios A/B have no fault routes to hit.

**Manual** (separate terminals — or background them with logs; the log location matters for the scenarios):

**a) person-api (:8002)**
```sh
cd services/person-api
DATABASE_URL="postgresql+asyncpg://localhost:5432/person_api" \
SENTINEL_URL="http://127.0.0.1:8001" \
OTEL_TEST_MODE="1" \
uv run python -m uvicorn app.main:app --host 127.0.0.1 --port 8002 > /tmp/person-api.log 2>&1 &
```
`SENTINEL_URL` is the switch that arms the error reporter; unset = the reporter is a complete no-op (zero outbound connections).

**b) aiops-sentinel (:8001)**
```sh
cd services/aiops-sentinel
uv run python -m uvicorn aiops_sentinel.api:app --host 127.0.0.1 --port 8001 > /tmp/sentinel.log 2>&1 &
```
No env exports needed for the reference stack — the Settings defaults (model `Qwen4-35B-A3B-oQ4e-mtp`, base URL `http://127.0.0.1:8000/v1`, key `1234`, openwindow at `http://127.0.0.1:8003`) already match. One v4 exception: export the SAME `SENTINEL_CONTROL_TOKEN` to all three services (the launcher generates it for you — see above). Sentinel's mutator routes fail closed (503) until it is configured, and the dashboard proxies and person-api's reporter present it as Bearer. Override per knob: `SENTINEL_QWEN_MODEL`, `SENTINEL_QWEN_BASE_URL`, `SENTINEL_QWEN_API_KEY`, `SENTINEL_LLM_TIMEOUT_SECONDS` (default 30), `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` (default 0.6 — set `1.1` to force every execution through the approval path, which is what certify does). At startup the app runs the model preflight, builds the RAG index, prunes expired state, sweeps crashed operations (`EXECUTING` → `UNKNOWN`), and runs an initial approval sweep; the sweep then repeats every `SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS` (default 60, `≤ 0` disables the periodic pass). It settles approval-past-TTL threads: expired PENDING rows become EXPIRED, and their parked graphs are resumed through a defensive path so every incident reaches a terminal ROI instead of accumulating zombie approvals. All durable state lives in one SQLite file: `services/aiops-sentinel/state/sentinel.sqlite` (WAL mode).

**c) openwindow (:8003)**
```sh
cd apps/openwindow
uv run python manage.py migrate
DJANGO_DEBUG=true DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost \
uv run python manage.py runserver 127.0.0.1:8003 --noreload > /tmp/openwindow.log 2>&1 &
```
By default it persists incidents in local SQLite (`apps/openwindow/openwindow/db.sqlite3`); set `DJANGO_DB_URL="postgresql://<user>@localhost:5432/<db>"` to use Postgres. The dashboard's decision proxy already targets Sentinel (`SENTINEL_URL` default `http://127.0.0.1:8001`) — override only if you moved ports. The browser stays same-origin: every Sentinel call the dashboard makes happens server-side.

**Health checks** (each is a readiness probe):
```sh
curl -s http://127.0.0.1:8002/health     # {"status":"healthy",...}
curl -s http://127.0.0.1:8001/health
curl -s http://127.0.0.1:8003/health/
```

Dashboard: open **http://127.0.0.1:8003/dashboard/**.

## 4. Scenario A — real DB timeout (the showcase)

person-api has an engine-wide DB query timeout guard (`DB_QUERY_TIMEOUT`, default **1.0 s**) — PostgreSQL's `statement_timeout` bounds *every* real query, and the delay route layers an explicit `asyncio.wait_for` guard on top. Hitting the delay route with a longer sleep makes a real query breach it:

```sh
curl -s -i "http://127.0.0.1:8002/test/db-delay?delay=5"
```

**Expect:** `504` whose body carries the timeout signature (e.g. `database query timeout after 1.0s (pg_sleep 5.0s exceeded DB_QUERY_TIMEOUT)`), and an `X-Request-ID` response header — write that id down.

Then watch the dashboard (or poll `curl -s http://127.0.0.1:8003/dashboard/data/ | python3 -m json.tool`): a NEW incident for target resource `person-api` (ingest posts the service as `target_resource` — no path suffix) appears within seconds. Ingest is best-effort at the policy gate — it fires for every outcome, including before an approval interrupt — and the dashboard polls every 10 s. Check the JSON row:

- `root_cause` — the LLM's explanation.
- `confidence` — 0..1 (citation validation halves it per dropped citation, so this is post-validation).
- `citations` — the v2 shape: each carries a `kind` (`trace` / `chunk` / `log`), a `ref`, a `quote` for chunk citations, and the `verified` flag set by Sentinel's citation validation; failed citations are dropped, never shown.
- `policy_mode` + `policy_reason` — the gate's decision and why. The dashboard renders MANUAL_REVIEW rows with a MANUAL REVIEW badge and the reason as text.
- `dry_run_payload` — for a MANUAL_REVIEW incident this is an empty object (no action was authorized); the dashboard renders "no remediation payload — manual review", never a bare `{}`. An approval-path incident carries the frozen payload instead: `action`, `target`, `preview`, `reversible`, `approval_id`.
- `roi` — `manual_base_minutes` (the cited runbook's knowledge-base baseline), `agent_seconds` (measured from the server's receive time, not the event stamp), `tool_seconds`, `approval_wait_seconds`, `adjustment_factors`, `time_saved_minutes`, `writeback_status`, and `outcome` — the lifecycle story: `executed` / `rejected` / `expired` / `manual_review` / `not_executed` (rows written before this feature carry no `outcome` key and read as executed).

**ROI card semantics:** the dashboard card tells that story honestly. An executed outcome keeps the time-saved headline. A non-executed outcome (`expired` — the approval sweep settled it, `rejected` — a human said no, `manual_review`, `not_executed`) replaces the headline with the outcome line: the agent-time line stays (the analysis was real work), but no phantom minutes are celebrated. An incident with no ROI yet that is awaiting a decision renders "pending approval — no decision yet" instead of "unavailable". The cumulative time-saved chip sums executed outcomes (and legacy outcome-less rows) only.

**Expected routing for this scenario: MANUAL_REVIEW.** The RCA prompt tells the LLM to propose `manual_review` whenever the evidence doesn't support a whitelisted action — a bare query timeout doesn't confirm pool exhaustion, so neither `flush_cache` nor `reset_pool` is supported — and an action outside the whitelist is the gate's first row. (A fallback RCA, or one with zero verified citations, fail-safes to MANUAL_REVIEW too.) What you should see:

- The dashboard row carries the **MANUAL REVIEW** badge with the policy reason as text (e.g. "action 'manual_review' is not in the remediation whitelist"), and the dry-run block reads "no remediation payload — manual review".
- Nothing executes: no approval row exists for the incident, no operation record, no execution attempt — `GET /api/v1/executions` shows nothing new. A human decides the follow-up.
- Trace verification still works: the incident's `raw_log` carries the real trace id — `grep <your X-Request-ID> /tmp/sentinel-ops/person-api.log` (launcher stack) or `/tmp/person-api.log` (manual launch, §3) and the JSON line's `trace_id` (32 hex chars) matches.

The other two outcomes are reachable in other setups:

- **APPROVAL_REQUIRED**: `reset_pool` is always approval-required (high risk — scenario B's reliable outcome); anything below the confidence threshold lands here too. The row waits in `GET /api/v1/approvals?status=PENDING` — scenario C decides it.
- **AUTO**: a whitelisted low-risk action (`flush_cache`) + confidence ≥ 0.6 + ≥1 verified runbook citation executes inline:
  ```sh
  curl -s http://127.0.0.1:8001/api/v1/executions | python3 -m json.tool
  # → status "SUCCEEDED", dry_run false, mode "auto", attempt_no 1
  ```
  A bare DB timeout rarely gets here — the evidence doesn't support the action.

For either executing outcome, the operation record carries the audit trail — `curl -s http://127.0.0.1:8001/api/v1/operations | python3 -m json.tool` — its `evidence` block holds the trace/request ids at decision time.

**Control (no false positives):** `curl -s -i "http://127.0.0.1:8002/test/db-delay?delay=0.3"` → 200 → **no incident** is created for it.

**Pool sanity after the 504:** `curl -s http://127.0.0.1:8002/api/v1/telemetry/pool` → `concurrency_in_use` back to 0 (no reservation leak on the timeout path).

## 5. Scenario B — pool exhaustion (503 storm)

person-api admits at most `MAX_CONCURRENT` (10) requests concurrently; requests beyond that get a real `503` — which the reporter ships. The tested E2E does this deterministically in three moves; do the same:

```sh
# 1. Create the worker the flood will hit
curl -s -X POST http://127.0.0.1:8002/api/v1/active/workers \
  -H 'content-type: application/json' -d '{"name":"manual-pool-test","status":"active"}'
# → 201, note the "id" value = <worker-id>

# 2. Occupy all 10 concurrency slots with slow (but healthy, error-free) requests
for i in $(seq 10); do
  curl -s "http://127.0.0.1:8002/test/delay?delay=8" > /dev/null &
done

# 3. ~2 s later, fire 12 real lookups concurrently — the limit is fully saturated
sleep 2
for i in $(seq 12); do
  curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:8002/api/v1/active/workers/<worker-id>" &
done | sort | uniq -c
sleep 8   # let the slot-holders drain
```

**Expect a wall of `503`s** (with the slots saturated, nearly every flood lookup is rejected; the tested E2E asserts at least one). Each 503 carries its own `X-Request-ID` and reaches the reporter. The dashboard shows a NEW incident for target resource `person-api` (ingest posts the service as `target_resource` — no path suffix; the request path feeds the endpoint fingerprint, not the target): pool-exhaustion runbook class, LLM-named root cause, and — with the slots saturated — the dry-run action typically `reset_pool`, which is **always approval-required** (high risk, shared pool state). That makes this scenario the reliable input for scenario C. Several 503s landing before the first RCA completes may coalesce: openwindow's ingest guard absorbs identical `(root_cause, target_resource)` evidence for 10 minutes (answering with the existing id), so expect one incident for the storm, not one per 503.

Pool sanity afterwards: `curl -s http://127.0.0.1:8002/api/v1/telemetry/pool` → `concurrency_in_use` back to 0.

**Control:** 10-or-fewer concurrent requests produce **no** incidents. 4xx responses (e.g. `curl /api/v1/active/workers/nonexistent` → 404) are **never** reported — that's by design.

## 6. Scenario C — decide an approval into execution

v2 decisions are keyed by **thread_id** (the approval row), not by incident id — the approval queue is the sole decision surface, and the dashboard's incident table is read-only.

1. Find the pending approval:
   ```sh
   curl -s "http://127.0.0.1:8001/api/v1/approvals?status=PENDING" | python3 -m json.tool
   ```
   → `approvals[].thread_id` (shape `incident-…`), plus the action, risk class, confidence, RCA summary, citations, the frozen dry-run preview, and `expires_at` (30-minute TTL from creation). The dashboard's approval-queue section renders the same feed.

2. Decide — either click **Approve**/**Reject** on the dashboard (the buttons post through the same-origin proxy), or go direct:
   ```sh
   curl -s -X POST http://127.0.0.1:8001/api/v1/execute \
     -H 'Content-Type: application/json' \
     -H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN" \
     -d '{"thread_id":"incident-<...>","approved":true,"approved_by":"your-name","note":"optional"}' \
     | python3 -m json.tool
   ```
   Every direct mutator call carries `Authorization: Bearer $SENTINEL_CONTROL_TOKEN` (v4's control-plane secret); the token is launcher-generated and printed nowhere — check the launching shell's environment, or re-set it explicitly (`export SENTINEL_CONTROL_TOKEN=...`) before launching.

3. **Expect:** 200 with `status: "EXECUTED"` (approve) or `"REJECTED"` (reject), plus `operation_id` and `operation_status` (`SUCCEEDED` / `REJECTED`). On approve, Sentinel resumes the paused graph: the execute node invokes the real remediation tool (in-process MCP), writes the attempt row, flips the openwindow incident to EXECUTED (guarded status write — Sentinel is the sole writer), and finalize writes ROI back. The endpoint **claims** the decision before resuming — it is the sole writer of approval decisions; resume only carries the same value in.

4. Proof of execution (deterministic, not log scraping):
   ```sh
   curl -s http://127.0.0.1:8001/api/v1/executions | python3 -m json.tool
   ```
   → a row with `status: "SUCCEEDED"`, `dry_run: false` (v2 executes for real), `mode: "approved"`, `action`, `target`, `operation_id`, `attempt_no: 1`, `duration_ms`. The full story: `curl -s http://127.0.0.1:8001/api/v1/operations/<operation_id> | python3 -m json.tool`.

5. Idempotency guard: deciding the same thread again returns 200 with `status: "ALREADY_DECIDED"` and no second execution appears. An approval past its `expires_at` answers `"EXPIRED"` — an expired approval can never execute. You usually don't have to discover this yourself: the approval sweep settles expired approvals on its own — the row flips to EXPIRED, the parked graph resumes through a defensive path to a terminal ROI with `outcome: "expired"` (dashboard card: "approval expired — not executed", no time-saved headline). Late clicks are safe: the claim guard means a decision after settlement writes nothing and resumes nothing.

6. Takeover instead of execution (you handle it by hand):
   ```sh
   curl -s -X POST http://127.0.0.1:8001/api/v1/approvals/<thread_id>/acknowledge \
     -H 'Content-Type: application/json' \
     -H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN" \
     -d '{"acknowledged_by":"your-name","note":"handling by hand"}'
   ```
   → `status: "ACKNOWLEDGED"`. Recorded, never executes, and the paused graph is never resumed. Same via the CLI (run CLI commands from `services/aiops-sentinel/`):
   ```sh
   uv run python -m aiops_sentinel acknowledge --thread <thread_id> --by your-name
   ```

If nothing is pending because everything landed on AUTO (default threshold 0.6 + verified citations): restart Sentinel with `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` to force the approval path — that's certify's posture — and re-run scenario B.

## 7. Scenario D — talk to Sentinel directly (analyze + CLI + MCP)

You can feed an error event straight into Sentinel — the exact shape the reporter sends (a frozen contract). This body is a deliberate **backfill**: the event's timestamp is hours in the past, so you can watch the honest ROI a stale stamp gets:

```sh
# event timestamp: 6 hours ago (any stale stamp works — the exact value is not the point)
STALE_TS=$(python3 -c 'import datetime as dt; print((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"))')
curl -s -X POST http://127.0.0.1:8001/api/v1/analyze \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN" \
  -d "{\"service\":\"person-api\",\"method\":\"GET\",\"path\":\"/api/v1/active/workers?limit=100\",\"status_code\":503,\"timestamp\":\"$STALE_TS\",\"request_id\":\"manual-test-1\",\"trace_id\":\"0000000000000000000000000000dead\",\"span_id\":null,\"error_detail\":\"Too Many Requests: concurrency limit exceeded\"}" \
  | python3 -m json.tool
```

**Expect:** 200 with `analysis_id` (= thread_id), `incident_id`, `root_cause`, `confidence`, `reasoning`, `citations` (verified flags), `recommended_action`, the `dry_run` payload, `policy_mode`, `approval` (non-null iff APPROVAL_REQUIRED, with `expires_at`), `execution` (non-null iff AUTO — the inline result), `roi`, and `degraded`. Bad input gets 4xx (schema-invalid body → 422, malformed timestamp → 400); analyze never 5xxs on input — every LLM failure rides the graph's fallback path instead (`fallback: true` + `fallback_reason`).

**Check the roi — this is the backfill demo.** The response carries `roi` on every path (terminal, or paused for approval):

- `roi.agent_seconds` — the request's **actual processing budget**: seconds, bounded by the LLM + tool timeouts. NOT the gap between the event's timestamp and now. Sentinel stamps `received_at` with the server clock at analyze entry and measures from there — a stamp-driven implementation would have booked ~6 hours of "agent time" for this event.
- `roi.time_saved_minutes` — the runbook's knowledge-base baseline minus the measured agent time: positive and honest, not driven strongly negative by the stale stamp alone.

Send the **exact same body again** → the analysis still runs (new `analysis_id`), but openwindow's 10-minute idempotency guard absorbs the ingest: the same `incident_id` comes back and the dashboard shows one incident, not two.

Without HTTP, the CLI (from `services/aiops-sentinel/`):
```sh
uv run python -m aiops_sentinel preflight          # is the configured model served? exit 0/1
uv run python -m aiops_sentinel analyze --file event.json   # run the graph on an event file; prints terminal state + thread_id
uv run python -m aiops_sentinel approvals          # list approval rows (--status PENDING,EXPIRED,...)
uv run python -m aiops_sentinel reindex            # force a wholesale RAG rebuild
```
Exit codes: 0 success, 1 guarded refusal (the CLI's vocabulary for 4xx), 2 runtime failure.

From the repo root, the live output-boundary probe (no flags, no mocks — exactly what production sends):

```sh
uv run python scripts/check_llm.py   # exit 0 healthy / 1 degenerate output / 2 server unreachable / 3 environment error
```

External MCP hosts (Claude Desktop/Code, Cursor) talk to the same typed tool registry over streamable HTTP at `http://127.0.0.1:8001/mcp` — localhost only; a non-localhost `Host` header gets a 421 by design. Client config lives in `services/aiops-sentinel/README.md`.

## 8. Operations, reconcile, retry (v2's durable records)

Every remediation decision is a durable operation record (`op-…`) carrying its authorizing approval ref, the frozen dry-run payload, and evidence; each **actual handler invocation** adds an execution attempt row. When a side effect's outcome can't be proven (handler timeout, crash mid-execution), the operation lands in `UNKNOWN` — the startup sweep moves leftover `EXECUTING` rows there. Nothing auto-retries, ever; resolution is operator-initiated:

```sh
# what's out there?
curl -s http://127.0.0.1:8001/api/v1/operations | python3 -m json.tool
curl -s http://127.0.0.1:8001/api/v1/operations/<operation_id> | python3 -m json.tool

# UNKNOWN: ask the target itself whether the action applied, then decide
curl -s -X POST http://127.0.0.1:8001/api/v1/operations/<operation_id>/reconcile \
  -H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN"
curl -s -X POST http://127.0.0.1:8001/api/v1/operations/<operation_id>/retry \
  -H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN"
# or the CLI equivalents (from services/aiops-sentinel/):
uv run python -m aiops_sentinel reconcile --operation <operation_id>
uv run python -m aiops_sentinel retry --operation <operation_id>
```

Reconcile runs the action's own reconcile handler against the target and prints the verdict (`applied` / `not_applied` / `unknown`) plus the updated operation status; retry re-invokes the frozen action under the same operation — allowed for `FAILED`, or `UNKNOWN` with a stored `not_applied` verdict, never a blind retry. The dashboard's reconciliation queue, decision history, and execution-history sections render the same data.

## 9. Telemetry endpoints (person-api)

```sh
curl -s http://127.0.0.1:8002/api/v1/telemetry/pool    # pool size/checked-out/overflow, concurrency max/in-use, wait timeout
curl -s http://127.0.0.1:8002/api/v1/telemetry/cache   # hits, misses, entries, ttl
```

Pool: drive the fault scenarios above and confirm `concurrency_in_use` returns to 0 after everything drains (that's the "no leak" property the tests assert). Cache: create a worker, read it twice — second read is a hit; 404 reads move neither counter.

## 10. Verification battery (what CI-style runs do)

From the repo root:

```sh
uv run python scripts/run_all_tests.py    # 5 suites: person-api, aiops-sentinel, openwindow, chaos, integration (live)
uv run python scripts/certify.py          # end-gate: PREFLIGHT → TEST SUITES → DATASET LOAD → SLO → LIVE LOOP →
                                          # EVIDENCE VS RCA → HITL PROOF → CITATION PROOF → MCP CONTRACT →
                                          # RECONCILE PROOF → TIME SAVED → VERDICT
```

- `run_all_tests.py` — integration suite skips cleanly (with the address named) when the LLM/Postgres are absent; other precondition-gated suites skip likewise.
- `certify.py` — writes `reports/certification-<ts>.md` and **exits with the verdict**. It never silently passes: if PostgreSQL or the LLM is unreachable, `PREFLIGHT` is FAIL and it exits non-zero immediately (later sections are marked NOT RUN — that failure behavior is part of the contract; try it with the LLM stopped). `--model <id>` certifies a specific model (exported as `SENTINEL_QWEN_MODEL` before Settings resolve, so the flag and a plain env override resolve identically). Certify also runs Sentinel at `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` so the HITL/CITATION/RECONCILE proof sections deterministically exercise the approval path.
- SLO gate defaults: lookup warm p99 < 25 ms, indexed list warm p99 < 150 ms, overridable via `--lookup-p99-ms` / `--list-p99-ms` (or `SLO_LOOKUP_P99_MS` / `SLO_LIST_P99_MS`). Note: the gate measures client-observed HTTP latency; on a heavily loaded machine, 1–2 requests per concurrency-10 phase can be inflated by OS scheduling. If a lookup cell barely misses, check person-api's own log lines for that window (`duration_ms` in the JSON log gives the app-side truth) before concluding the service is slow.

## 11. Resetting and stopping

```sh
scripts/kill_sentinel_ops.sh    # stops the launch-script services (pidfiles first, port fallbacks after)

# or stop what you started manually (tune the patterns to however you launched each service)
pkill -f "uvicorn app.main:app"            # person-api
pkill -f "uvicorn aiops_sentinel.api:app"  # sentinel
pkill -f "manage.py runserver"             # openwindow

# fresh Sentinel state (checkpoints, RAG index, approvals, operations, attempts — one file):
rm services/aiops-sentinel/state/sentinel.sqlite
# the app recreates it at next startup and rebuilds the RAG index from the corpus

# fresh openwindow state (SQLite mode): delete + re-migrate
rm apps/openwindow/openwindow/db.sqlite3
(cd apps/openwindow && uv run python manage.py migrate)

# person_api data: re-load the dataset any time
uv run python scripts/load_workers.py
```

Retention is automatic: startup prunes execution/attempt rows older than `SENTINEL_EXECUTION_RETENTION_DAYS` (default 30) and settled checkpoint threads older than `SENTINEL_THREAD_RETENTION_DAYS` (default 7) — never a PENDING approval's thread. The automated harnesses (integration tests, certify) always use their own temporary `openwindow_test_<uuid>` databases — dropped on teardown; if one ever survives a crash, `DROP DATABASE openwindow_test_<uuid>;`.

## 12. Troubleshooting

| Symptom | Likely cause / check |
|---|---|
| No incident appears after a 504/503 | Is `SENTINEL_URL` set on person-api? (unset = no reporting, by design). Is Sentinel up (`curl :8001/health`)? Ingest is best-effort: if openwindow is down the analysis still completes and `incident_id` stays null — check the Sentinel log for the ingest warning. The reporter has a 30 s budget and swallows failures — check `/tmp/person-api.log` for the report attempt. |
| Sentinel refuses to start | Startup preflight: the configured model isn't served. Check `SENTINEL_QWEN_MODEL` against `curl :8000/v1/models`. That exit is correct behavior, not a bug. |
| Analysis is `degraded: true` / the RCA looks canned | The real LLM path failed (unreachable / timeout / validation). The response carries `fallback: true` + `fallback_reason` (`llm_unavailable`, `timeout`, `validation_failed`), and the policy forces MANUAL_REVIEW. Check `SENTINEL_LLM_TIMEOUT_SECONDS` (default 30) against your model's speed. |
| LLM calls 401/404 | Key: `SENTINEL_QWEN_API_KEY` (reference server: `1234`). 404 = model id not advertised by the server. |
| RCA looks degenerate (placeholder/repetitive text, no citations) | Run `uv run python scripts/check_llm.py`. Exit 1 = the output boundary failed against a live model (boundary/model problem — do not demo); exit 2 = the server is down, not a model failure; exit 3 = missing/empty RAG index — `reindex` first. |
| Execute returns `EXPIRED` | The approval TTL (default 30 min, `SENTINEL_APPROVAL_TTL_MINUTES`) elapsed. An expired approval can never execute — the approval sweep settles it automatically (card: "approval expired — not executed"); re-trigger the fault for a fresh approval. |
| Execute returns `ALREADY_DECIDED` | The thread was already decided (or acknowledged) — expected on a double-click; the claim-style guard makes a second decision a no-op. |
| Operation stuck in `UNKNOWN` | The handler's outcome couldn't be proven (timeout/crash). Reconcile against the target, then retry if the verdict allows — see §8. Never blind-retry. |
| `/mcp` answers 421 | Non-localhost `Host` header — the MCP mount is localhost-only by design. |
| Person-api 503 on a normal request | 10 in-flight already — normal limiter behavior; check `/api/v1/telemetry/pool`. |
| `certify.py` PREFLIGHT FAIL | One of the canonical dependencies is down — `localhost:5432` or `http://127.0.0.1:8000/v1`. That exit is correct behavior, not a bug. |
| `certify.py` SLO FAIL, app looks fast | The gate measures client-observed HTTP latency; on a busy machine, 1–2 outliers per concurrency-10 cell can trip it. Check app-side `duration_ms` in `/tmp/person-api.log` for that window — small app times = machine contention, retry when quiet. |
| Port already in use | `lsof -nP -iTCP:8001 -iTCP:8002 -iTCP:8003 -sTCP:LISTEN`; stale harness child from a killed run — kill it and drop any surviving `openwindow_test_%` database. |

## 13. Port & env quick reference

| Port | Service | Anything you must set |
|---|---|---|
| 8000 | LLM (yours) | your server's model id + key |
| 5432 | PostgreSQL | `person_api` DB + `workers` table |
| 8001 | aiops-sentinel | nothing required — the Settings defaults match the reference stack; `SENTINEL_QWEN_MODEL` only if your server serves a different model; `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` to force the approval path |
| 8002 | person-api | `SENTINEL_URL` to arm the error reporter; `OTEL_TEST_MODE=1` to mount the `/test/*` fault routes; `DATABASE_URL` default is already right |
| 8003 | openwindow | `DJANGO_DB_URL` only if you want Postgres instead of local SQLite; `SENTINEL_URL` (decision-proxy target) default is already right |

Every Sentinel knob is a `SENTINEL_*` env var over `aiops_sentinel.config.Settings`: model/base-url/key, `LLM_TIMEOUT_SECONDS`, `LLM_REPAIR_RETRIES`, `CONFIDENCE_AUTO_THRESHOLD`, `APPROVAL_TTL_MINUTES`, `TOOL_TIMEOUT_SECONDS`, the two retention-day knobs, `RAG_TOP_K`, `CORRELATION_WINDOW_SECONDS`, `STATE_DB_PATH`, `OPENWINDOW_URL`, `PERSON_API_URL`. Full list with defaults: `services/aiops-sentinel/aiops_sentinel/config.py`.
