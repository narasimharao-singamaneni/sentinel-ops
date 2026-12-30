# Operations Scripts Reference

Per-script reference for everything in `scripts/`. The repo-level design (services, data flow, why things are shaped this way) lives in [docs/dev/architecture.md](../dev/architecture.md) — that document is the source of truth. For day-to-day usage context see [docs/guide/getting-started.md](../guide/getting-started.md); for the test/certification strategy see [docs/testing/testing-strategy.md](../testing/testing-strategy.md).

`scripts/demo_reset.sh`, `scripts/test_demo_reset.py`, and `scripts/test_run_all_tests.py` are out of scope for this reference — the first two are local demo utilities, the third is the unit test for `run_all_tests.py` itself.

## Script inventory

| Script | Purpose | Writes artifacts | Exit codes |
|---|---|---|---|
| `launch_sentinel_ops.sh` | Boot the three-service stack with readiness checks and rollback | `/tmp/sentinel-ops/*.log`, `*.pid`; applies openwindow migrations | 0 ok; 1 any failure/signal |
| `kill_sentinel_ops.sh` | Stop the stack, verify ports free | Removes pidfiles | 0 stopped; 1 port still in use |
| `check_llm.py` | Live LLM output-boundary probe (no mocks) | None (read-only DB open) | 0 healthy; 1 degenerate; 2 unreachable; 3 environment |
| `load_workers.py` | Load the 200K worker dataset into PostgreSQL | Truncates + repopulates `workers` table | 0 counts match; 1 count mismatch; 2 DB unreachable |
| `bench_latency.py` | Live latency benchmark + SLO gate for person-api | `reports/latency-<ts>.json` and `.md` | 0 SLO PASS; 1 SLO FAIL; 2 benchmark error |
| `run_all_tests.py` | Master runner for all five test suites | None (child suites may write their own logs) | 0 pass/skip; 1 any failure; 128+signum on signal |
| `certify.py` | 12-section end-gate certification | `reports/certification-<ts>.md`, SLO bench reports, temp logs | 0 PASS; 1 FAIL; 128+signum on signal |

---

## launch_sentinel_ops.sh

Boots the full local stack: openwindow migrations first, then the three services in dependency order (person-api :8002, sentinel :8001, openwindow :8003), each with a readiness poll and full rollback on failure. Requires `.venv` (`uv sync --all-packages` first).

```bash
scripts/launch_sentinel_ops.sh
```

### Key behaviors

**Control-plane secret by inheritance, never on a command line** (`scripts/launch_sentinel_ops.sh`):

```bash
if [ -z "${SENTINEL_CONTROL_TOKEN:-}" ]; then
  SENTINEL_CONTROL_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi
export SENTINEL_CONTROL_TOKEN
```

An explicitly set `SENTINEL_CONTROL_TOKEN` wins; otherwise one is generated per launch. All three children inherit it via the environment, keeping it out of `ps` output and logs.

**Migrations before anything starts** (idempotent; a migrate error aborts the launch):

```bash
echo "openwindow: applying migrations (manage.py migrate --noinput)..."
if ! (cd "$ROOT/apps/openwindow" && "$PY" manage.py migrate --noinput); then
  echo "error: openwindow migrations failed — launch aborted; fix the error above and re-run" >&2
  exit 1
fi
```

**Port holders are verified, not trusted.** An occupied port is only accepted when the holder answers the expected health endpoint — and when the payload declares an identity, it must match:

```bash
if port_in_use "$port"; then
  # v9 (m30): the old shape skipped ANY holder and returned 0 — the
  # banner then declared a stack running over a foreign process. Now the
  # holder must answer the expected health endpoint (with matching
  # identity where declared); anything else aborts, naming port + service.
  if holder_answers_health "$health" "$name"; then
    echo "$name: port $port already in use — holder answers $health; keeping the existing service"
    return 0
  fi
  abort_launch "$name cannot start: port $port is occupied by a process that does not answer $health as $name"
fi
```

**Rollback covers exactly what this run started.** PID files are recorded before each readiness wait, so a service that never becomes ready is still this run's to stop. Signals (INT/TERM) during the sequence trigger the same rollback:

```bash
on_launch_signal() {
  trap - INT TERM
  echo "launcher: received signal — rolling back services started by this run" >&2
  rollback_run
  exit 1
}
trap on_launch_signal INT TERM
```

The success banner is reached only when all three services are ready (or a verified pre-existing holder keeps the port); after the banner, traps are cleared (`trap - INT TERM`) because rolling back a declared-running stack would be wrong.

### Service map

| Service | Port | Health | Command |
|---|---|---|---|
| person-api | 8002 | `http://127.0.0.1:8002/health` | `uvicorn app.main:app` (env: `DATABASE_URL`, `SENTINEL_URL`, `OTEL_TEST_MODE=1`) |
| sentinel | 8001 | `http://127.0.0.1:8001/health` | `uvicorn aiops_sentinel.api:app` (no explicit env; Settings defaults + `SENTINEL_*` overrides) |
| openwindow | 8003 | `http://127.0.0.1:8003/health/` | `manage.py runserver 127.0.0.1:8003 --noreload` |

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 1 | `.venv` python missing; migrations failed; occupied port not held by the expected service; a service failed readiness (last 20 log lines printed); INT/TERM during launch |
| 0 | All three services ready (or verified pre-existing), banner printed |

Artifacts: per-service logs and pidfiles in `/tmp/sentinel-ops/` (`person-api.log`, `sentinel.log`, `openwindow.log`, plus `.pid` files). On failure, those run-started services are stopped and their pidfiles removed by `rollback_run`.

---

## kill_sentinel_ops.sh

Stops the stack by pidfile, then sweeps any leftover processes by command-line pattern, then verifies the ports are actually free.

```bash
scripts/kill_sentinel_ops.sh
```

### Key behaviors

Graceful stop with escalation, per service (`scripts/kill_sentinel_ops.sh`):

```bash
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null
    local i
    for i in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.3
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null
    fi
```

After pidfile stops, a pattern-based `pkill` sweep covers processes started outside the launcher:

```bash
if port_in_use 8002; then
  pkill -f "uvicorn app\.main:app .*--port 8002" 2>/dev/null || true
fi
```

The script is only done when all three ports are free:

```bash
sleep 1
for port in 8001 8002 8003; do
  if port_in_use "$port"; then
    echo "port $port still in use — check manually" >&2
    exit 1
  fi
done
```

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 0 | All services stopped, ports 8001/8002/8003 free |
| 1 | A port still in use after the full stop sequence — manual intervention needed |

Artifacts: it removes `/tmp/sentinel-ops/*.pid` files; logs are left in place.

---

## check_llm.py

Live probe of the production LLM output boundary — a pre-demo / pre-release gate. It exercises the real `QwenStructuredLLM.complete_structured` (in-band schema delivery, raw-completion JSON extraction, placeholder guards) plus the real `validate_citations` against a read-only open of the live state DB, riding a fixed synthetic 503 pool-exhaustion incident plus one runbook chunk from the live RAG index. No mocks, no flags; settings come from the `SENTINEL_*` environment exactly as production reads them.

```bash
uv run python scripts/check_llm.py
```

### Exit codes (the 1-vs-2 split is the point)

An outage and a degeneracy demand different operator responses, so the codes split deliberately:

| Code | Meaning | Operator response |
|---|---|---|
| 0 | Healthy — parseable, non-placeholder RCA with at least one verified chunk citation | None |
| 1 | Degenerate/invalid output — server answered, boundary failed (unparseable, placeholder, or no verified chunk citation) | Investigate model/prompt/boundary |
| 2 | Server unreachable/timeout (`LLMUnavailable` with reason `llm_unavailable` or `timeout`) — NOT a model failure | Start or fix the LLM server |
| 3 | Environment error — missing index/DB file, no runbook chunk to probe, bad settings, import failure, or probe crash | Fix the environment |

### Key behaviors

The probe message shape is pinned to production (`scripts/check_llm.py`):

```python
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload)},
    ]
```

A shape-parity test (`tests/test_check_llm_probe.py`) calls `build_probe_messages` directly, so prompt drift breaks a test rather than silently probing a stale shape.

Environment failures are never reported as model failure — e.g. a missing state DB:

```python
    if not db_path.exists():
        return _fail(
            EXIT_ENVIRONMENT,
            f"state DB not found at {db_path} — run scripts/launch_sentinel_ops.sh "
            "(it builds the RAG index at startup) or scripts/demo_reset.sh first",
        )
```

The state DB is opened strictly read-only: `aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True)`. Citations verify iff the quote is a verbatim substring of the indexed chunk body; drops halve confidence. On PASS it prints the model, endpoint, runbook chunk, root cause, raw-to-post-validation confidence, and verified quotes.

Artifacts: none — the probe never mutates state or writes reports.

---

## load_workers.py

Loads the 200K worker dataset into the existing local PostgreSQL `person_api` database (the instance person-api is already integrated with). Used by hand and by `certify.py` (DATASET LOAD section).

```bash
uv run python scripts/load_workers.py
```

### Key behaviors

Wipe, then chunked bulk insert of exactly 50,000 active + 150,000 inactive workers, 5,000 rows per chunk (`scripts/load_workers.py`):

```python
        await conn.execute("TRUNCATE workers")
```

```python
INSERT_SQL = "INSERT INTO workers (id, name, status) VALUES ($1, $2, $3)"
```

Post-load self-check — the script proves its own result rather than trusting the insert loop:

```python
        if (active, inactive, total) != (CHECK_ACTIVE, CHECK_INACTIVE, CHECK_TOTAL):
            print(
                "COUNT MISMATCH: loaded "
                f"{active} active / {inactive} inactive / {total} total; "
                f"check expects {CHECK_ACTIVE} / {CHECK_INACTIVE} / {CHECK_TOTAL}",
                file=sys.stderr,
            )
            return 1
```

Idempotent: a re-run yields identical counts (the truncate makes each run a full reload). Prints per-status counts, total, and elapsed time. No CLI flags; target DSN is hard-coded:

```python
DSN = "postgresql://localhost:5432/person_api"
```

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 0 | Counts match the self-check targets (50,000 / 150,000 / 200,000) |
| 1 | Count mismatch after load |
| 2 | Could not reach PostgreSQL (`OSError` during connect) |

Artifacts: mutates the `workers` table (this is its purpose). Writes no report files.

---

## bench_latency.py

Live latency benchmark for person-api over the 200K dataset, with an SLO gate. Runs real HTTP against a live person-api (default `http://127.0.0.1:8002`, which must be running against the 200K-worker PostgreSQL dataset). Also invoked by `certify.py` (SLO section) against a dedicated bench server.

```bash
uv run python scripts/bench_latency.py
```

### CLI flags

Verbatim argparse setup (`scripts/bench_latency.py`):

```python
    parser = argparse.ArgumentParser(description="person-api 200K latency benchmark with SLO gate")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="live person-api base URL")
    parser.add_argument("--requests", type=int, default=DEFAULT_REQUESTS, help="timed requests per type/level")
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP, help="warmup requests per type/level")
    parser.add_argument(
        "--lookup-p99-ms",
        type=float,
        default=float(os.getenv("SLO_LOOKUP_P99_MS", "25")),
        help="SLO threshold (ms) for PK lookup warm p99 (default 25)",
    )
    parser.add_argument(
        "--list-p99-ms",
        type=float,
        default=float(os.getenv("SLO_LIST_P99_MS", "150")),
        help="SLO threshold (ms) for indexed list warm p99 (default 150)",
    )
```

Environment: `PERSON_API_DSN` (default `postgresql://localhost:5432/person_api`), `PERSON_API_URL` (default `http://127.0.0.1:8002`), `SLO_LOOKUP_P99_MS`, `SLO_LIST_P99_MS`.

### What it measures

- Query types: PK lookup (active worker), PK lookup (inactive worker), indexed list (status filter, `limit=100`).
- Volume: 200 timed requests per type at concurrency 1 and 10; 20 warmup requests per type/level excluded from the gate.
- Client: raw asyncio HTTP/1.1 keep-alive connections, deliberately not httpx:

```python
Measurement client: raw asyncio HTTP/1.1 keep-alive connections (no
httpx). httpx's per-request machinery intermittently stalls whole waves
of in-flight requests on this host — a measurement artifact that fails
the p99 gate even when the server handler itself is sub-millisecond.
```

- GC is disabled during measurement in the bench process (`gc.collect(); gc.disable()`) because GC pauses in the measuring process stall the event loop and fail the p99 gate regardless of server health.

### SLO gate

Warm p99 at BOTH concurrency levels must pass, per `scripts/bench_latency.py`:

```python
    overall = all(c["passed"] for c in checks)
    verdict = "SLO PASS" if overall else "SLO FAIL"
```

Thresholds: lookups `< --lookup-p99-ms` (default 25), list `< --list-p99-ms` (default 150). Gate fail prints `SLO FAIL` and exits non-zero.

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 0 | SLO PASS |
| 1 | SLO FAIL (also the `SystemExit("dataset incomplete: ...")` path when the dataset lacks an active or inactive worker) |
| 2 | Benchmark error — person-api unreachable, `/health` not 200, non-200 responses during a phase, DB unreachable (`OSError`/`RuntimeError`) |

### Artifacts

Writes `reports/latency-<ts>.json` and `reports/latency-<ts>.md` (timestamp `YYYYMMDDTHHMMSSZ`) containing host/environment, PostgreSQL version, dataset counts, warmup counts, concurrency levels, thresholds, p50/p95/p99 per type/level (warm and warmup), the per-check SLO gate table, and the verdict.

---

## run_all_tests.py

Master integration test runner for the monorepo. Executes pytest across all five suites in order, each in its own process group with its own timeout budget, after a `uv sync --all-packages` pre-flight. No CLI flags.

```bash
uv run python scripts/run_all_tests.py
```

### The five suites

From `SUITES` in `scripts/run_all_tests.py`:

| # | Suite | Working directory | Pytest args | Timeout | Description |
|---|---|---|---|---|---|
| 1 | person-api | `services/person-api` | `pytest tests/ -v --tb=short` | 120s | FastAPI endpoint & telemetry tests |
| 2 | aiops-sentinel | `services/aiops-sentinel` | `pytest tests/ -v --tb=short` | 120s | AI Ops engine — graph, HITL, RAG, policy, operations, API contract, MCP tools + unit suites |
| 3 | openwindow | `apps/openwindow` | `pytest tests/ -v --tb=short` | 120s | Django dashboard (approval queue, reconciliation, history), ingestion, models |
| 4 | chaos | `chaos` | `pytest test_chaos_harness.py -v --tb=short` | 600s | Chaos harness — 6 failure scenarios |
| 5 | integration | `integration` | `pytest tests/ -v --tb=short` | 900s | No-mock live E2E — requires real LLM + Postgres (skips cleanly when absent) |

Every test file under `services/`, `apps/`, `chaos/`, and `integration/` is reachable: each suite runs pytest discovery over its own `tests/` dir, so no suite is double-registered and none is orphaned.

### Gate mechanics

**Per-suite timeout is a deadline join, not a post-EOF wait.** The child is spawned with `start_new_session=True` and its output is read on a worker thread under `reader.join(timeout)`, so the budget bounds the whole child run. On expiry the runner kills the entire process group:

```python
        reader.join(timeout)

        if reader.is_alive():
            # Budget exceeded: kill the whole process group so no orphaned
            # pytest survives holding ports 8001-8003 for the next suite's
            # port-availability guard, then bound the pipe teardown and reap.
            elapsed = time.time() - start
            print(f"\nTimeout after {elapsed:.1f}s — killing process group")
            _kill_process_group(proc)
```

**Per-suite status** is derived from the pytest summary line and exit code:

```python
        passed, skipped, _failed = _parse_pytest_summary(summary_line)
        if proc.returncode != 0:
            status = "FAIL"
        elif passed == 0 and skipped > 0:
            status = "SKIP"
        else:
            status = "PASS"
```

**Signal cascade (M4).** INT/TERM to the runner kills the live suite's whole process group and exits non-zero; remaining suites are skipped. Suites run in their own sessions, so an external kill over the runner's group would otherwise orphan the live suite:

```python
def _on_signal(signum, _frame) -> None:
    """INT/TERM to the runner: kill the running suite's whole process
    group, then exit non-zero. Runs in the main thread (Python delivers
    signals there); SystemExit skips the remaining suites — it is a
    BaseException, so the suite loop's ``except Exception`` cannot
    swallow it."""
    if _CURRENT_PROC is not None and _CURRENT_PROC.poll() is None:
        _kill_process_group(_CURRENT_PROC)
    raise SystemExit(128 + signum)
```

**Missing tests directory tolerance.** A suite whose `tests/` directory is absent skips cleanly instead of failing the run — defense against a broken/partial checkout, not migration scaffolding.

**Pre-flight sync.** `uv sync --all-packages` runs first (300s timeout); a non-zero sync result prints a warning but does not abort.

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 0 | All suites passed, or some skipped (external dependencies absent — e.g. integration suite without live LLM/Postgres) |
| 1 | At least one suite FAIL, TIMEOUT, or ERROR |
| 128+signum | INT/TERM received mid-run (running suite's process group killed first) |

Artifacts: the runner itself writes none; child suites may write their own logs (e.g. `integration/logs/`).

---

## certify.py

End-gate certification runner (Task 6.2 / D14, v2). The release gate: twelve numbered sections run in order, each recording PASS/FAIL gates and evidence, culminating in an OVERALL VERDICT. It never silently passes — an absent PostgreSQL or LLM means PREFLIGHT FAIL and immediate non-zero exit.

```bash
uv run python scripts/certify.py
```

### CLI flags

Verbatim argparse setup (`scripts/certify.py`):

```python
    parser = argparse.ArgumentParser(description="Sentinel-Ops end-gate certification (D14)")
    parser.add_argument(
        "--model",
        default=None,
        help="model id to certify — exported as SENTINEL_QWEN_MODEL before "
        "Settings resolve, so the flag and a plain env override resolve "
        "identically (D1). Default: whatever omlx currently serves.",
    )
    parser.add_argument(
        "--lookup-p99-ms",
        type=float,
        default=float(os.getenv("SLO_LOOKUP_P99_MS", "25")),
        help="SLO threshold (ms) for PK lookup warm p99 (default 25)",
    )
    parser.add_argument(
        "--list-p99-ms",
        type=float,
        default=float(os.getenv("SLO_LIST_P99_MS", "150")),
        help="SLO threshold (ms) for indexed list warm p99 (default 150)",
    )
```

Environment overrides for failure-path proofs: `CERTIFY_PG_ADDR` (default `localhost:5432`), `CERTIFY_LLM_URL` (default `http://127.0.0.1:8000/v1`). `--model` works by exporting `SENTINEL_QWEN_MODEL` before any `Settings()` read, so the flag and a plain env override resolve identically.

### The twelve certification sections

Sections 1-4 are an abort chain: a FAIL stops the run and the remaining sections are padded as `NOT RUN — aborted at <name>.` Sections 5-11 have no abort chain — one shared live session collects evidence, and six synchronous renderers turn it into gates, so a partial failure still reports complete evidence.

| # | Section | Function | What it does | Key gates |
|---|---|---|---|---|
| 1 | PREFLIGHT | `run_preflight()` | PostgreSQL AND the LLM reachable; configured model (`SENTINEL_QWEN_MODEL` via Sentinel's Settings — single source, D1) served, available-models listing recorded; langgraph-trio lockstep; MCP mount health; corpus coverage lint. Stale-model warning is non-fatal. | `PostgreSQL reachable at <addr>`, `configured model <id> is served (D1)`, `LLM reachable at <url>`, lockstep imports, MCP mount health |
| 2 | TEST SUITES | `run_test_suites()` | All five suites via `scripts/run_all_tests.py`, streamed under a 3600s budget (`SUITE_BUDGET_S`); per-suite collected/passed counts recorded | `master runner exit code 0`, `all five suites reported`, `no suite FAIL/TIMEOUT/ERROR`, `integration suite ran live (status PASS)` — preflight proved LLM+PG reachable, so the live E2E must have actually run, not skipped |
| 3 | DATASET LOAD | `run_dataset_load()` | `scripts/load_workers.py` (200K workers) | `loader exit code 0`, `counts 50,000 / 150,000 / 200,000` |
| 4 | SLO | `run_slo()` | Starts a dedicated person-api on :8002 (GC disabled via a generated `sitecustomize.py`, `OTEL_TEST_MODE=1`), waits for readiness, runs `scripts/bench_latency.py`, stops the server | `port 8002 free`, `benchmark exit code 0 (SLO PASS)` |
| 5 | LIVE LOOP | `run_live_session()` + `run_live_loop(evidence)` | One dedicated live harness (three real services + unique temp openwindow DB + real per-session state file) runs TWO injections: A = real reporter path (`GET /test/db-delay?delay=5` → 504 → incident) with honest terminal; B = one saturation burst in three phases (harvest → RECONCILE under fresh saturation → HITL drain + approve) | `dedicated harness came up`, `live loop ran to completion`, injection A/B phase gates |
| 6 | EVIDENCE VS RCA | `run_evidence_vs_rca(evidence)` | Observed fault evidence side-by-side with the generated RCA (root cause, confidence, trace link, recommended action, whitelist check, v2 ROI summary) | `RCA available to compare`, evidence/whitelist/ROI gates |
| 7 | HITL PROOF | `run_hitl_proof(evidence)` | `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` (a config knob, never a mock) forced APPROVAL_REQUIRED on a real injected incident; approval through openwindow's decision proxy after the limiter drains reaches EXECUTED with final roi | threshold gate (`THRESHOLD == "1.1"`), approval-to-EXECUTED gates |
| 8 | CITATION PROOF | `run_citation_proof(evidence)` | Every cited chunk id in the live RCA output exists in the real index and every quote matches the chunk body | per-citation existence/quote gates |
| 9 | MCP CONTRACT | `run_mcp_contract(evidence)` | Each read tool exercised in-process AND over HTTP against the live mount | `<label>: exercised` gates for in-process and HTTP sides |
| 10 | RECONCILE PROOF | `run_reconcile_proof(evidence)` | `POST /api/v1/operations/{id}/reconcile` on the UNKNOWN operation after a real mutating execution attempt; the declared handler reads LIVE person-api telemetry and the verdict is derived from that real snapshot, never invented | reconcile verdict gates against the live snapshot |
| 11 | TIME SAVED | `run_time_saved(evidence)` | Per-incident table in the v2 ROI shape (manual base, agent seconds, approval-wait seconds, tool time, time saved); `writeback_status` labels, never null/fabricated, never a crash | ROI table completeness gates |
| 12 | OVERALL VERDICT | `write_and_exit()` (in `main`) | PASS only if every gate section is green; the verdict block records the model id and confidence threshold used | All 11 gate sections PASS |

Note the two-function shape of sections 5-11: `run_live_session()` returns an evidence `dict`, not a `Section` — it only COLLECTS; the six renderers (`run_live_loop`, `run_evidence_vs_rca`, `run_hitl_proof`, `run_citation_proof`, `run_mcp_contract`, `run_reconcile_proof`, plus `run_time_saved`) each own their own gates. A missing piece renders as an honest FAIL gate — never a crash mid-report, never a silent pass.

### How PASS/FAIL is decided

Each section is a `Section` dataclass accumulating named gates:

```python
    def gate(self, label: str, ok: bool, detail: str = "") -> None:
        self.gates.append((label, ok))
        mark = "PASS" if ok else "FAIL"
        self.add(f"- {mark} {label}" + (f" — {detail}" if detail else ""))

    def pass_gates(self, detail: str = "") -> None:
        self.add("")
        ok = all(ok for _label, ok in self.gates) if self.gates else False
        self.status = "PASS" if ok else "FAIL"
        if detail:
            self.add(f"_Status: {self.status} — {detail}_")
```

A section is PASS only if it recorded at least one gate and every gate is true. Unhandled exceptions in sections 1-4 become an explicit FAIL gate (`"preflight ran to completion"`), never a silent pass. The verdict itself:

```python
    status_by_name = {s.name: s.status for s in padded}
    failing = [name for name in GATE_SECTIONS if status_by_name.get(name) != "PASS"]
    verdict = "PASS" if not failing else "FAIL"
```

`GATE_SECTIONS` lists the eleven gate sections; anything not PASS — including a `NOT RUN` padded section after an abort — fails the verdict. The runner exits with the verdict:

```python
    sys.exit(0 if verdict == "PASS" else 1)
```

### Certification pipeline

```mermaid
flowchart TD
    M["main() — resolve model via SENTINEL_QWEN_MODEL, install signal handlers"] --> S1
    subgraph abort["Abort chain — FAIL stops the run; rest padded NOT RUN"]
        S1["1. PREFLIGHT<br/>PG + LLM + model + lockstep + MCP + corpus"]
        S2["2. TEST SUITES<br/>run_all_tests.py under 3600s budget"]
        S3["3. DATASET LOAD<br/>load_workers.py — 200K workers"]
        S4["4. SLO<br/>dedicated person-api :8002 + bench_latency.py"]
    end
    S1 -->|PASS| S2 -->|PASS| S3 -->|PASS| S4 -->|PASS| LS
    subgraph live["One live session, six sections — no abort chain"]
        LS["run_live_session() — dedicated harness:<br/>injection A (504 reporter path) +<br/>injection B (saturation: harvest/reconcile/HITL)"]
        LS --> E["evidence dict"]
        E --> S5["5. LIVE LOOP"]
        E --> S6["6. EVIDENCE VS RCA"]
        E --> S7["7. HITL PROOF"]
        E --> S8["8. CITATION PROOF"]
        E --> S9["9. MCP CONTRACT"]
        E --> S10["10. RECONCILE PROOF"]
        E --> S11["11. TIME SAVED"]
    end
    S4 --> LS
    S5 --> V
    S6 --> V
    S7 --> V
    S8 --> V
    S9 --> V
    S10 --> V
    S11 --> V["12. OVERALL VERDICT<br/>PASS only if all 11 gate sections green"]
    S1 -.->|FAIL| WX["write_and_exit: pad NOT RUN,<br/>write report, exit 1"]
    S2 -.->|FAIL| WX
    S3 -.->|FAIL| WX
    S4 -.->|FAIL| WX
    V --> WX2["write reports/certification-&lt;ts&gt;.md<br/>exit 0 PASS / 1 FAIL"]
```

### Key behaviors

**Preflight is a hard stop.** From the module docstring (`scripts/certify.py`):

```python
    # 1. PREFLIGHT — hard stop on failure; certification never silently
    # passes (spec: absent PostgreSQL/LLM -> FAIL + non-zero exit).
    preflight = run_preflight()
```

**Signal safety.** If the runner itself is killed mid-section, tracked children are stopped (TERM→KILL escalation) and the temp database is dropped best-effort, then `os._exit(128 + signum)`. Because suites spawned by section 2 run in their own sessions, the cascade is explicit: certify kills the `run_all_tests.py` child, whose own trap kills the live suite's group.

**Stale-model warning.** Preflight compares the current model id against the most recent previous certification report (grepping its `- Model (SENTINEL_QWEN_MODEL via Sentinel's Settings): \`...\`` line) and warns — non-fatally — when they differ.

**SLO section hygiene.** The dedicated bench server runs with GC disabled (injected via a generated `sitecustomize.py` so the uvicorn command line stays untouched) and `OTEL_TEST_MODE=1` (no OTLP collector exists in the certification environment; the localhost:4317 exporter's retries stall the event loop and corrupt the SLO tail). The server is stopped in a `finally` regardless of outcome.

### Exit codes and failure modes

| Code | Cause |
|---|---|
| 0 | OVERALL VERDICT: PASS |
| 1 | OVERALL VERDICT: FAIL (any gate section not PASS, including abort-padded sections) |
| 128+signum | INT/TERM received — children torn down, temp DB dropped best-effort |

### Artifacts

- `reports/certification-<ts>.md` — the full report: host/environment/Python, preflight targets, model id, confidence threshold, every section's gates and evidence, the verdict block (model + threshold recorded so every verdict is attributable), and a section status table.
- Section 3 mutates the `workers` table via `load_workers.py`.
- Section 4 spawns `bench_latency.py`, which writes `reports/latency-<ts>.json` / `.md`.
- Section 4 also writes `integration/logs/person-api-cert-slo-<ts>.log` and a `integration/logs/slo-no-gc-<ts>/sitecustomize.py`.
- Section 5 creates a unique temp openwindow database and per-session state file; teardown (normal or signal) drops them, naming any orphan it could not drop.

---

## Cross-references

- Repo design and testing architecture: [docs/dev/architecture.md](../dev/architecture.md) (source of truth)
- Quickstart and script usage in context: [docs/guide/getting-started.md](../guide/getting-started.md)
- Test and certification strategy: [docs/testing/testing-strategy.md](../testing/testing-strategy.md)
