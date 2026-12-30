# Sentinel-Ops

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](.python-version)

**A real fault → a real local LLM root-causes it with verified citations → a human approves → real remediation executes → ROI is measured.** An end-to-end, self-hosted AIOps loop: no Docker, no cloud, no mocks in the verification path. Every service, the PostgreSQL database, and the LLM run on your machine.

**Scenario A — DB timeout → root cause → human approval → executed remediation** (15s):

https://github.com/user-attachments/assets/b4ec0d55-7a79-44de-aece-55dc554a1b31

**Scenario B — saturation burst → duplicate harvest → reconciliation** (21s):

https://github.com/user-attachments/assets/b88693d7-8f65-4030-ab4a-f397dd401278

## Prove it yourself in ~2 minutes

The integration suite spawns all three services itself, creates a unique temporary PostgreSQL database (migrated, then dropped on teardown), runs the real fault → RCA → dashboard → approval loop against the real local LLM, and cleans up after itself:

```sh
cd integration && uv run pytest tests/ -v --tb=short
```

If a dependency is missing, the suite skips cleanly and names the exact address in the skip reason (`localhost:5432`, `http://127.0.0.1:8000/v1`). It never fabricates a dependency.

## What the loop does

1. **person-api (:8002)** fails a request (504 or 503) against real PostgreSQL, emitting one structured JSON log line per request with the live OTel trace id.
2. On **5xx only** (never 4xx), its error reporter POSTs the event — with the real trace id — to **aiops-sentinel (:8001)** at `POST /api/v1/analyze`.
3. Sentinel runs its LangGraph pipeline: correlate → structured-LLM RCA (root cause, confidence, **verified citations** against a local runbook corpus) → deterministic policy gate (**AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW**) → ROI report.
4. The incident lands in **openwindow (:8003)** with duplicate suppression; the dashboard (`/dashboard/`, 10 s polling of `/dashboard/data/`) shows citations, the dry-run payload, and a time-saved card.
5. A human decides in the approval queue (the sole decision surface); Sentinel executes the whitelisted action through its in-process MCP tool, records a durable operation + execution attempt, and writes the incident to `EXECUTED`.

```mermaid
graph LR
  A[person-api :8002] -->|5xx event + trace id| B[aiops-sentinel :8001]
  B -->|RCA + citations + ROI| C[openwindow :8003 dashboard]
  C -->|approve / reject| B
  B -->|whitelisted action via MCP| D[operation record + execution attempt]
```

## System map

| Component | Port | Role |
|---|---|---|
| LLM (operator-run server) | `8000` | Qwen model at `http://127.0.0.1:8000/v1` (OpenAI-compatible); the only LLM in any verification path |
| PostgreSQL (Homebrew) | `5432` | `person_api` database with the `workers` table (200K rows after the loader); test suites get unique temporary `openwindow_test_<uuid>` databases, migrated before use and dropped on teardown |
| aiops-sentinel | `8001` | LangGraph RCA service: `GET /health`, `POST /api/v1/analyze`, `POST /api/v1/execute` (approve/reject), `GET /api/v1/approvals`, `GET /api/v1/operations`, `GET /api/v1/executions`, `POST /api/v1/rag/reindex`, MCP at `/mcp` |
| person-api | `8002` | FastAPI worker service with X-Request-ID middleware, structured JSON logging (real OTel trace/span ids), pool + cache telemetry, DB query timeout guard, `/test/db-delay` chaos route, and the 5xx-only Sentinel error reporter |
| openwindow | `8003` | Django incident store + dashboard: `GET /health/`, `POST /api/v1/incidents`, `GET /dashboard/`, `GET /dashboard/data/`, approval queue + decision/acknowledge/reconcile/retry proxies |

The data-flow detail — error-reporter semantics, citation verification, the policy gate, and the approval-to-execution path — is documented in [USER_GUIDE.md](USER_GUIDE.md) and `docs/dev/architecture.md`.

## Certification: the evidence model

`scripts/certify.py` runs, in order: **PREFLIGHT → TEST SUITES → DATASET LOAD (200K) → SLO → LIVE LOOP (its own harness + one live DB-timeout injection) → EVIDENCE VS RCA → HITL PROOF → CITATION PROOF → MCP CONTRACT → RECONCILE PROOF → TIME SAVED → OVERALL VERDICT**, writes `reports/certification-<ts>.md`, and exits with the verdict. SLO thresholds default to lookup warm p99 < 25 ms and indexed-list warm p99 < 150 ms (overridable: `--lookup-p99-ms`, `--list-p99-ms`, env `SLO_LOOKUP_P99_MS` / `SLO_LIST_P99_MS`).

Dependency behavior — the two modes are different by design:

- **Integration suite** skips cleanly when a dependency is absent, naming the exact address in the skip reason (PostgreSQL at `localhost:5432`; LLM at `http://127.0.0.1:8000/v1`).
- **Certification never silently passes**: if PostgreSQL or the LLM is unreachable, PREFLIGHT is FAIL, the runner exits non-zero immediately, and the report marks every later section `NOT RUN` (failed-preflight behavior is part of the documented contract, including with the LLM stopped).

The evidence is reproducible, not just asserted: the repo tracks `reports/baseline.md` and the current certification report, while further runs are regenerated locally — certification and latency reports embed host info, so `reports/` is gitignored by default and one command re-derives the whole chain.

Latest certification: [reports/certification-20261230T001108Z.md](reports/certification-20261230T001108Z.md) — 12/12 sections PASS (PREFLIGHT → TEST SUITES → DATASET LOAD → SLO → LIVE LOOP → EVIDENCE VS RCA → HITL PROOF → CITATION PROOF → MCP CONTRACT → RECONCILE PROOF → TIME SAVED → OVERALL VERDICT), 689 collected tests, SLO lookup p99 0.46 ms / list p99 13.5 ms against 25/150 ms thresholds.

## Verification scope: what "no mocks" means here

The no-mock claim is **scoped**: the integration suite and `certify.py` are mock-free by construction — real processes over real localhost HTTP, real PostgreSQL, the real LLM at port 8000, with the integration spec explicitly forbidding `MockTransport`, `ASGITransport`, in-process cross-service test clients, monkeypatched internals, fake DB drivers, fake LLM servers, and stubbed subprocesses. Unit tests, by contrast, inject deterministic doubles via protocol injection — never `unittest.mock.patch` of internals (design D12; detail in the Sentinel README). The rule is asymmetric on purpose: mocks are allowed at unit boundaries, forbidden at integration boundaries, where the integration *is* the claim.

## Quickstart

One uv environment for the whole repo: a single `pyproject.toml`, a single `uv.lock`, and a single `.venv` at the repo root. All five suites (person-api, aiops-sentinel, openwindow, chaos, integration) share that env; each member directory keeps a `pytest.ini` with its own suite config, so `uv run pytest` works from the root or from inside a member directory alike.

Prerequisites (no installs are performed by this repo):

1. Local PostgreSQL on `localhost:5432` with a `person_api` database and `workers` table (Homebrew `postgresql@16` is the reference setup; see `reports/baseline.md`).
2. A real LLM server on `http://127.0.0.1:8000/v1` (OpenAI-compatible) serving the model Sentinel pins. The model id has a single source — `services/aiops-sentinel/aiops_sentinel/config.py`'s `QWEN_MODEL` default (current: `Qwen4-35B-A3B-oQ4e-mtp`); the harness and certify import it (design D1) and never pin their own, so your server must advertise that id (override with `SENTINEL_QWEN_MODEL` to swap). Sentinel's startup preflight refuses to boot when the configured model isn't served — a wrong pin is a loud startup failure, never a silent fallback.

Then, from the repo root:

```sh
uv sync                                    # one env for all five suites
uv run python scripts/run_all_tests.py     # all five suites
uv run python scripts/certify.py           # end-gate certification (design D14)
```

Individual suites: `uv run pytest tests/ -v` from inside each member directory. The integration suite needs the live LLM + Postgres (see above) and takes ~2 minutes.

## Repository layout

```
services/person-api/       the instrumented worker service (FastAPI)
services/aiops-sentinel/   the AIOps engine + HTTP service (LangGraph pipeline, runbook RAG, MCP tools, policy gate, ROI)
apps/openwindow/           incident store + dashboard (Django)
chaos/                     chaos harness — real failure scenarios against the stack
integration/               no-mock live E2E suite (spawns real services, real Postgres, real LLM)
scripts/                   run_all_tests.py, launch_sentinel_ops.sh, kill_sentinel_ops.sh, load_workers.py, bench_latency.py, check_llm.py, certify.py
reports/                   baseline, latency benchmark, and certification reports
openspec/                  change proposals/specs for this system (design decisions D1–D14)
```

## Running the whole stack

```sh
./scripts/launch_sentinel_ops.sh   # person-api :8002, sentinel :8001, openwindow :8003
./scripts/kill_sentinel_ops.sh     # stops all three; ports 8001–8003 freed
```

Every service binds loopback (`127.0.0.1`). The launch script applies openwindow's migrations first (a migrate error aborts the launch with a clear message), generates the shared control-plane token (`SENTINEL_CONTROL_TOKEN`, inherited by all three services through the environment — never printed, never on a command line), gives person-api its Postgres DSN, `SENTINEL_URL`, and `OTEL_TEST_MODE=1`, starts Sentinel with **no** env vars (its `Settings` defaults win — model id, base URL, service URLs; override per-knob with `SENTINEL_*`), and waits for a 200 from each health endpoint before starting the next. Logs + pids go to `/tmp/sentinel-ops/`. Health probes: `http://127.0.0.1:8002/health`, `http://127.0.0.1:8001/health`, `http://127.0.0.1:8003/health/`.

## openwindow dev commands

The `openwindow` package is installed into the shared env by `uv sync`. Run the dashboard server (Django) from `apps/openwindow`:

```sh
cd apps/openwindow
DJANGO_DEBUG=true DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost \
  uv run python manage.py runserver 127.0.0.1:8003 --noreload
```

## Test suites

Five suites, **689 tests** (verified by collection): person-api 121, aiops-sentinel 346, openwindow 182, chaos 17, integration 23. Run them all with `uv run python scripts/run_all_tests.py`, or per-suite from inside each member directory.

## Notes

- The chaos suite's live `db-timeout` tests are precondition-gated on a live person-api at `http://127.0.0.1:8002` backed by PostgreSQL and skip otherwise (in-process chaos scenarios always run).
- The 200K loader (`scripts/load_workers.py`) wipes and reloads `workers`; it is idempotent and self-checks its counts.
- Each member directory has its own README with API/scheme detail; `openspec/changes/` holds the full design (D1–D14).

## More documentation

- **[USER_GUIDE.md](USER_GUIDE.md)** — the operator guide: scenarios A–D (real DB timeout, pool exhaustion, approval-to-execution, direct Sentinel/MCP), telemetry endpoints, reset procedures, troubleshooting.
- **docs/dev/architecture.md** — topology, decisions, frozen contracts.
- **Per-service READMEs** — API and scheme detail for each component.

## License

MIT License

Copyright (c) 2026 narasimharao-singamaneni

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.