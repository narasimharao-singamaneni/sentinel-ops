# Design: Sentinel-Ops v2 — Stateful AIOps Engine (LangGraph · Runbook RAG · MCP)

**Date:** 2026-12-04 · **Scope:** rewrite of `services/aiops-sentinel` per the v2 implementation plan, with cross-cutting fixes carried from the v1 architecture review. Implements the plan's three pillars — LangGraph state machine, runbook RAG, MCP tools — while preserving the zero-mock (scoped), zero-Docker, single-`uv`-environment, localhost-only contract.

---

## Context

### Current state (v1, verified 2026-12-04)

Three services on one machine: `person-api` (:8002, FastAPI + async SQLAlchemy + OTel + PostgreSQL `person_api` at :5432), `aiops-sentinel` (:8001, FastAPI, linear runbook analyzer, **no DB of its own**), `openwindow` (:8003, Django, incidents + dashboard, SQLite default). The v1 loop is real end-to-end: fault → 5xx → error-reporter POSTs `/api/v1/analyze` (fire-and-forget, 30s) → LLM RCA → incident ingest → dashboard → human approve → `POST /api/v1/execute` → dry-run execution record → ROI write-back.

The v1 review (this repo, `main`) found the living code well-calibrated but with contract drift and residue. Findings v2 must fix by construction:

| v1 finding | v2 treatment |
|---|---|
| **H1** model-pin drift (`launch_sentinel_ops.sh` pins Qwen3.6, harness pins Qwen3.8; drift silently degrades every RCA to fallback) | D1 — single source of truth + startup preflight; hard-fail, never silent |
| **H2** "never 5xx" hole (`llm.py:87` `choices[0]` IndexError escapes the except clause) | D7 — one wrapped LLM entry point catching everything |
| **H3** `DB_QUERY_TIMEOUT` guards only `/test/db-delay`, not real queries | D11 — `statement_timeout` on the person-api engine |
| **M1** wildcard CORS + no auth; binding not explicitly loopback | D11 — explicit `127.0.0.1` binds everywhere |
| **M3** `/test/*` routes ship ungated in prod code | D11 — env-gated mounting |
| **M4** unbounded in-memory `_executions` list, lost on restart | D9 — durable SQLite execution/approval store |
| **M5** gen-1 engine dead; `Correlator` never wired; README describes machinery that doesn't run | D3 + D11 — correlate node is real; gen-1 deleted |
| **M6** openwindow dead code (unmounted ninja `api.py`, stubs, legacy Groq executor) | D11 — deletion pass |
| **M9** `distinct_error_signatures`/`distinct_services` hardcoded to 1; `/roi` write-back status unchecked | D10 — computed from real correlation; checked write-back |
| 7 unused root deps (`smolagents`, `ddgs`, `bs4`, `slowapi`, `rich`, `python-dateutil`, `alembic`) | D11 — dropped |

### Verified environment facts (2026-12-04, first-hand)

- omlx server (:8000) serves: `Qwen4-35B-A3B-oQ4e-mtp` (target), `Qwen3.8-27B-oQ4e-mtp`, `DeepSeek-R1-Distill-Qwen-14B-8bit`, `Qwen2.5-Coder-3B-Instruct-4bit`. **Only one large chat model is resident at a time** — Qwen4 ↔ Qwen3.8 requires a server-side swap.
- `/v1/embeddings` exists but **no embedding model is loaded**; probing it with the Qwen4 model returns `invalid_request_error` ("not an embedding model").
- **`response_format: {"type": "json_schema", "strict": true}` works** — live probe against Qwen4 returned schema-exact JSON in 0.52s (77 tok/s generation). This is the foundation of D7.
- Python 3.12.13; no `langgraph`/`mcp` packages in the current env; no per-service `pyproject.toml` — the repo is one root project and services are plain directories on `sys.path` (chaos uses `pythonpath = ../services/person-api`).
- **Package-name collision hazard:** person-api and sentinel both use `app/` as their package name. Any test run with both roots on `sys.path` makes `import app` ambiguous. v2 resolves this (D11).
- No `docs/dev/architecture.md` exists in the project.
- Host: 128 GB RAM, macOS, uv-only, no Docker.

### v2 plan review verdict

The attached plan (`sentinel_ops_v2_architecture_implementation_plan.md`) is directionally right — the four-node decomposition, typed state, citation contract, and policy gate are the correct shape. Five things need correction before implementation:

| Plan says | Verdict | v2 design |
|---|---|---|
| Pin `Qwen3.8-27B-oQ4e-mtp` in the plan text (§1, §3B.2, §5.3) | **Stale + recreates v1's H1 bug.** The operator moved to Qwen4-35B-A3B; hardcoding any model string in code, scripts, harnesses, or docs is precisely how the 3.6/3.8 drift happened | D1 — `QWEN_MODEL` single source of truth, default Qwen4-35B-A3B-oQ4e-mtp, startup preflight validates it against `/v1/models` |
| "MCP Tool Servers" as standalone servers with a client wrapper (§3C, `mcp/server.py` + `mcp/client.py`) | **Half-right.** Two invocation paths (graph→client→wire vs. external host→wire) invite divergence — the exact disease that killed v1's unmounted ninja `api.py` | D6 — tools defined once in a typed registry; MCP adapter exposes the same registry; the graph invokes tools **through the in-process MCP client**, so there is exactly one invocation path |
| RAG with "embeddings/lexical retrieval" (§3A, §4 `rag/index.py`) | **Embeddings not runnable today** (no embedding model on the server; loading one competes with the one-model-at-a-time constraint) and the corpus is ~95 lines of runbooks | D5 — FTS5 lexical retrieval as the v2 default with the same citation contract; `Embedder` protocol as the documented escape hatch with a trigger condition |
| Diagram arrow: MCP tools → `openwindow & POST /api/v1/execute` (§2) | **Inverted.** openwindow's approve action calls sentinel's `/api/v1/execute`; sentinel tools never call openwindow's execute. Sentinel does POST *incident status/ROI* to openwindow | D3/D6 — corrected topology below |
| `src/aiops_sentinel/` layout (§4) | **Workable but off-convention.** The repo has no per-service packaging; openwindow uses a flat nested package (`apps/openwindow/openwindow/`). A `src/` dir buys nothing without a per-service `pyproject.toml` | D11 — `services/aiops-sentinel/aiops_sentinel/` flat package; also kills the `app`-collision hazard |

Everything else in the plan — node responsibilities, citation requirements, milestone structure, certification goal — is kept.

### Independent design verification (2026-12-04)

This design passed an independent verification review that probed every third-party claim empirically rather than from memory: `langgraph==1.2.25` + `langgraph-checkpoint-sqlite==3.1.3` installed in a scratch venv and behavior-probed (resume validation, retry-after-failure semantics, `response_schema`, saver lifecycle), the `mcp==2.3.0` API surface checked against official SDK docs, omlx probed live with this design's actual `RCAResult` schema under strict mode, FTS5 query hazards probed on the host's sqlite 3.51, and repo facts confirmed against source. The review's findings — two critical bugs in the HITL mechanics, three high-severity issues, plus improvements — are **folded into this document**: retryable resumes via `interrupt(..., response_schema=...)` (D2/D4), insert-if-absent approval writes (D4/D8), the saver lifecycle — no `close()`, exiting the connection's context is the shutdown (Implementation Detail), the FTS5 query sanitizer (D5), and the porter tokenizer in the DDL (Data Storage). The architecture verdict is unchanged: alternatives genuinely considered, proportionality holds.

---

## References

- LangGraph research report (2026-12-04, PyPI JSON API + docs.langchain.com + GitHub issues): langgraph 1.2.25 stable, semver enforced since 1.0.0 (2025-10-17); hard deps `langchain-core`, `langgraph-checkpoint`, `langgraph-prebuilt`, `langgraph-sdk`, `pydantic`, `xxhash`; ~41 transitive packages incl. `langsmith` → `httpx2` (count corrected by the dependency probe to 58 total / ~55 transitive — D2); `interrupt()`/`Command(resume=...)` HITL model; resume re-executes the node from the top; `langgraph-checkpoint-sqlite` 3.1.3 provides `AsyncSqliteSaver`; lockstep-pinning rule for langgraph/prebuilt/checkpoint.
- MCP SDK research report (2026-12-04, PyPI + py.sdk.modelcontextprotocol.io + LF blog): official `mcp` 2.3.0 (MIT, Linux Foundation–governed since 2025-12-09); `MCPServer` + `@mcp.tool()` typed-hint API; `streamable_http_app()` + Starlette `Mount` pattern with `session_manager.run()` in host lifespan; default localhost-only security (421); in-process `Client(server, raise_exceptions=True)` for tests; requires `httpx2>=2.10`, `mcp-types==2.3.0`, clean FastAPI/Starlette compat on Python 3.12; Q8 verdict — MCP pays off at interop boundaries, in-process registry inside a trusted boundary.
- Live probes: `/v1/models`, `/v1/embeddings` (rejected), `json_schema strict` chat completion (accepted) against `http://127.0.0.1:8000` — 2026-12-04.
- v1 architecture review of this repo (findings H1–H3, M1–M9, L1–L2 referenced above).
- v1 archived design `openspec/changes/archive/2026-09-27-end-to-end-rca-pipeline/design.md` (D1–D15) — v2 supersedes D2 (in-memory executions), D5-ish (static runbook lookup), and the engine-generation decisions.

---

## Goals / Non-Goals

**Goals:**

- Rewrite `services/aiops-sentinel` as a LangGraph stateful engine: 4 core nodes + finalize, Pydantic state, conditional routing.
- Durable human-in-the-loop: `interrupt()` pause at the policy gate, SQLite checkpointer, approve/reject/expire/acknowledge lifecycle, resume-after-restart proof.
- Runbook RAG with a verified citation contract (`doc_id`, `section`, chunk id, score); corpus = runbooks + chaos/failure signatures + resolved incidents from openwindow; lexical FTS5 retrieval.
- MCP tool layer: typed registry as the single tool definition; official `mcp` SDK adapter mounted into the same FastAPI app (streamable HTTP, localhost-only); graph invokes tools via the in-process MCP client.
- Protocol-level structured LLM output (`json_schema` strict) with Pydantic validation, one repair retry, and never-5xx degradation by construction.
- Policy gate: AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW routing with configurable confidence threshold and action risk classes.
- Durable `approval_requests` + `operations`/`execution_attempts` store replacing v1's in-memory list; `/api/v1/executions` kept backward-compatible for `certify.py`.
- Durable **Operation Record** (D14): one approved action stays identifiable across retries, workflow restarts, and multiple request/trace ids; a timeout resolves to `UNKNOWN` and is reconciled against the authoritative target before any retry — checkpoints track workflow state, the operation record tracks whether the external action completed.
- Operator-visible audit trail: every terminal approval decision (executed, rejected, expired, **acknowledged**) and every operation (AUTO or approved) is queryable via the API and visible on the dashboard — no recorded outcome is invisible (decision-history + execution-history sections, review round 2026-12-04).
- Model single-source-of-truth (`QWEN_MODEL`) with startup preflight against `/v1/models`; certification evidence records the model id.
- Carry the v1 fix list: H1–H3, M1, M3–M6, M9, unused deps.
- Extend `run_all_tests.py` / `certify.py`: new preflight checks and proof sections (HITL resume, citation verification, MCP contract in-process + over HTTP).
- ROI v2: real distinct-signature/service counters, approval-wait time, checked write-back.

**Non-Goals:**

- No embeddings/vector search in v2 (protocol + trigger documented; no embedding model on the server today).
- No OTel spans inside sentinel (trace-id passthrough + structured logs only; deferred with trigger).
- No auth/N-tier security beyond explicit loopback binds (unchanged scope: localhost reference system).
- No multi-model parallelism or model auto-swapping — the one-model-at-a-time constraint is handled by config + preflight + workflow docs, not orchestration.
- No changes to person-api's analyze contract (error-reporter POST shape is preserved byte-for-byte).
- No LangSmith/LangGraph Platform, no `langgraph-api` server, no Docker.
- No openwindow UI redesign — the dashboard keeps v1's page and poll pattern; the approval queue, reconciliation queue, decision-history and execution-history sections are additive sections on the same page, not a redesign.
- Span persistence / trace-context retrieval from person-api (deferred; the `get_trace_context` tool returns incident-history context only until then).

---

## Decisions

### D1: Model single source of truth + startup preflight

**Decision:** `QWEN_MODEL` is read from exactly one place — sentinel's `Settings` (env `SENTINEL_QWEN_MODEL`, default `Qwen4-35B-A3B-oQ4e-mtp`). No model id string appears in any launch script, conftest, certify section, README command, or source file other than that default. Every entry point that touches the LLM (sentinel startup, `certify.py`, `integration/conftest.py`, `scripts/launch_sentinel_ops.sh`) resolves the model through this one setting or passes it through from the environment.

At startup, sentinel's lifespan performs a **model preflight**: `GET {QWEN_BASE_URL}/models`; if `QWEN_MODEL` is not in the served list, the process **fails fast** with an actionable error naming the configured model and listing what the server actually serves. Runtime degradation (D7 fallback) remains for failures *during* a call; a wrong pin is a startup error, never a silent per-request fallback. This is the structural fix for v1's H1: the drift class of bug becomes impossible because there is nothing to drift, and the existing drift becomes a loud boot failure.

The one-model-at-a-time constraint (Qwen4 ↔ Qwen3.8 swap evicts the resident model — including the model the dev agent itself runs on) is handled as workflow, not code:

- `certify.py` takes `--model` (default: Sentinel's Settings default — the same single source, D1) and **records the model id in the certification evidence block**, so a verdict is always attributable to a specific model.
- `certify.py` preflight warns (non-fatal) when the evidence from the previous run recorded a different model id.
- README documents the swap procedure and the contention warning: certification against Qwen3.8 requires an omlx-side load that evicts Qwen4; run it from a dedicated session.

```python
# services/aiops-sentinel/aiops_sentinel/config.py
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SENTINEL_", env_file=".env", extra="ignore")

    QWEN_MODEL: str = "Qwen4-35B-A3B-oQ4e-mtp"   # the ONLY default in the repo
    QWEN_BASE_URL: str = "http://127.0.0.1:8000/v1"
    QWEN_API_KEY: str = Field(default="1234",
        description="local omlx dummy key — never a real credential; real "
                    "deployments source SENTINEL_QWEN_API_KEY from env")
    # ... (full table in Implementation Detail)

# services/aiops-sentinel/aiops_sentinel/llm/preflight.py
async def check_model_served(settings: Settings) -> None:
    """Raise ModelNotServed on startup if QWEN_MODEL is not in /v1/models.
    Error message lists configured model + served ids + the swap hint."""
```

`scripts/launch_sentinel_ops.sh` stops pinning a model entirely: it exports nothing and lets sentinel's Settings default win; operators override with `SENTINEL_QWEN_MODEL=...` when they intend to. `integration/conftest.py` imports the same default instead of restating it.

**Alternative considered:** a shared `.env` file read by all entry points. Rejected — a file can still drift from reality (someone edits one copy), and env vars are already the repo's mechanism; a single Settings default + preflight validation is strictly stronger than duplicated configuration.

**Alternative considered:** auto-swap models via the omlx API at runtime. Rejected — no verified swap API, it would kill the dev agent mid-session, and the constraint is a hardware/operator reality, not a software problem to solve.

**Trade-offs:** fail-fast startup means a stale pin takes the service down instead of degrading — that is the intent, but it makes `QWEN_MODEL` a deploy-time contract; operators changing models must restart sentinel. Acceptable at this scale.

### D2: LangGraph adoption, Pydantic state, lockstep pins

**Decision:** Adopt `langgraph` for the engine. The plan's HITL gate and durable pause/resume are exactly what LangGraph's runtime provides and what the alternatives (plain Python runner, openai-agents 0.x, pydantic-ai, stalled autogen) do not provide maturely. Research verified: 1.2.25 is post-1.0 stable with enforced semver (minors carry no breaking changes), MIT, async-first, Python ≥3.10.

Version policy — **pin the trio in lockstep** (proven breakage otherwise: `langgraph-prebuilt` 1.0.9 broke against older langgraph with `Cannot import name 'ServerInfo'`):

```toml
# root pyproject.toml (dependency group: sentinel-v2)
"langgraph==1.2.25",
"langgraph-checkpoint-sqlite==3.1.3",
# langgraph-prebuilt / langgraph-checkpoint / langgraph-sdk / langchain-core
# resolve via uv.lock; bump rules: change langgraph first, then re-lock the
# whole trio together, then run the graph test suite. Never bump one alone.
```

The checkpoint-sqlite floor is **≥3.1.2 for one advisory**: GHSA-6hmw-9432-67qq / CVE-2026-115883 — namespace labels containing `.` could reach other namespaces in the store backends (`langgraph-checkpoint-sqlite` <3.1.2 affected, `langgraph-checkpoint-postgres` <3.1.3; Moderate). The design uses a checkpointer, not stores, so the advisory's code path is not exercised — but the pin must clear every known advisory, not just the ones currently reachable, so nobody "simplifies" down to 3.1.1. A second, operational fact shapes D4's prune (verified against the pinned 3.1.3 and GitHub): `adelete_thread` does not call `setup()` itself on a fresh database — open issue langgraph#8549, and the fix PR #8577 was closed unmerged, never shipped — so the prune must run strictly after the startup `saver.setup()` (the lifespan below does). The sync `delete_thread` raises on the event loop (D4's prune uses `adelete_thread`).

State is a **Pydantic model**, not a TypedDict — the docs recommend TypedDict for most graphs, but Pydantic buys typed schemas for the resume payload and tool contracts. The resume validation that matters is **not** the state schema: an invalid `Command(resume=...)` value raises `ValidationError` (probe-verified on the pinned versions), and without a `response_schema` the invalid value is **persisted in the checkpoint** and re-delivered on retry — a malformed resume permanently poisons the thread (it looks retryable via `aget_state` but is not). Evidence note: the `ValidationError` and the fix below are probe-verified end-to-end on the pinned versions; the persist-and-redeliver mechanism is the original review's observation, not independently re-verified. The fix is `interrupt(payload, response_schema=ApprovalDecision)` (langgraph ≥1.2.12; the 1.2.25 pin qualifies): validation happens **before commit**, the interrupt stays pending, and a corrected retry succeeds — probe-verified end-to-end (invalid resume → `ValidationError` → interrupt stays pending → corrected resume succeeds → node re-executes from the top). `response_schema` is therefore load-bearing for the approval contract (D4), not an optimization. Nodes return partial dict updates; per-key behavior is default (last-write-wins) — no reducers needed because no node appends to shared collections concurrently.

LangSmith tracing ships as a hard transitive dep but stays **off**: no `LANGSMITH_API_KEY` in any harness, tracing opt-in only. The `httpx2` stack that langsmith pulls coexists with the repo's `httpx` pins (separate distributions; confirmed co-resident in the probe tree). Outbound service calls stay on `httpx` — no migration, no conflict.

**Lockfile caveat (verified against `uv.lock`, not memory):** the SDK compat checks were run against FastAPI 0.165 / Starlette 1.10; the repo lock currently holds **fastapi 0.141.1, starlette 1.4.1, pydantic 2.13.4**. `mcp==2.3.0` requires `starlette>=0.27` and `pydantic>=2.12.0`, which the locked versions satisfy — so resolution should be clean — but nobody has *run* that resolution yet. Migration step 3 adds the dependency group, re-locks, and **re-runs the compat check against the locked versions** before any v2 code imports them. The verified tree and the locked tree are not yet the same tree; the migration bridges them.

**Alternative considered:** plain Python state machine (the researcher's honest read for a 4-node linear pipeline: "~30-line program"). Rejected — it forfeits durable checkpointing, crash-resume, and interrupt-based HITL, which are the plan's pillars and the certification's proof targets. Hand-rolling restart-resumable pause state on SQLite is ~500 lines of exactly-the-hard-parts code that LangGraph provides tested. The dependency tax is the price of the runtime features; it is bounded by the lockstep rule and uv.lock. Measured, not estimated: a probe venv with exactly the three pins installs **58 packages total (~55 transitive)** — including langsmith 0.16.8, `httpx` + `httpx2` side by side, ormsgpack, and sqlite-vec (see D5 for the last one).

**Alternative considered:** `langgraph-checkpoint-postgres` (PostgresSaver). Rejected in favor of SQLite (D4).

**Trade-offs:** the env now carries langsmith + dual http stacks whether used or not; SDK minor bumps require the lockstep ritual; `Send`-to-unknown-node is silently dropped (open upstream issue) — the design avoids `Send` entirely (no fan-out in v2).

---

### D3: Graph topology

**Decision:** One `StateGraph` with five nodes — four from the plan plus a finalize node — and conditional edges off the policy gate. Two entry modes share the graph: `/api/v1/analyze` invokes from the start; `/api/v1/execute` resumes an interrupted thread. AUTO-mode execution happens inside the analyze invocation; APPROVAL_REQUIRED pauses at the gate; MANUAL_REVIEW terminates at finalize without executing.

```mermaid
graph TD
  START([START — incident event]) --> N1
  N1["1. correlate_and_retrieve<br/>group by fingerprint+window · FTS5 runbook retrieval<br/>compute distinct signatures/services"] --> N2
  N2["2. diagnose_rca<br/>complete_structured(LLMRCAOutput) → RCAResult.from_llm<br/>json_schema strict · 1 repair retry · fallback on failure<br/>build_dry_run when action ≠ manual_review — payload frozen downstream"] --> N3
  N3{"3. policy_gate<br/>(pure — no side effects before interrupt)"}
  N3 -->|AUTO| N4
  N3 -->|APPROVAL_REQUIRED| INT["interrupt(ApprovalInterruptPayload)<br/>approval_requests row: PENDING"]
  INT -.->|operator decides via<br/>openwindow → POST /api/v1/execute| RZ["resume value:<br/>ApprovalDecision (response_schema-validated)"]
  RZ --> N3b{"approval?"}
  N3b -->|approved| N4
  N3b -->|rejected / expired| N5
  N3 -->|MANUAL_REVIEW| N5
  N4["4. execute_remediation<br/>MCP tool via in-process Client:<br/>execute_remediation(frozen dry-run payload) (operation record: D14)<br/>openwindow status → EXECUTED"] --> N5
  N5["5. finalize<br/>ROI v2 compute · checked /roi write-back<br/>prune nothing · return terminal state"] --> ENDF([END])
```

Node contracts (signatures + side-effect classes; bodies in Implementation Detail):

```python
async def correlate_and_retrieve(state: GraphState) -> dict   # reads: openwindow incidents; writes: state.retrieved_chunks, state.correlation
async def diagnose_rca(state: GraphState) -> dict              # reads: LLM server, MCP build_dry_run (when action ≠ manual_review); writes: state.rca (or fallback rca), state.dry_run
async def policy_gate(state: GraphState) -> dict | interrupt   # PURE until interrupt(); writes: approval row + operation row (both insert-if-absent, D14)
async def execute_remediation(state: GraphState) -> dict       # reads: state.dry_run (frozen at diagnose_rca); writes: MCP execute_remediation call, operation + attempt rows (D14), openwindow status
async def finalize(state: GraphState) -> dict                  # writes: openwindow /roi (status-checked)
```

Routing table:

| Gate outcome | Edge | Execution inside analyze call? |
|---|---|---|
| `AUTO` | → `execute_remediation` | Yes (tools are local/fast; fits the 30s fire-and-forget budget) |
| `APPROVAL_REQUIRED` | `interrupt()` pauses thread | No — pauses; resumes only via `/api/v1/execute` |
| `MANUAL_REVIEW` | → `finalize` | No |
| Resume with `approved=False` (claimed) | → `finalize` (status REJECTED) | No |
| Resume with no claimed decision (stale/forged Command; past-`expires_at` resumes never leave the endpoint) | → `finalize` (defensive: operation EXPIRED, nothing executed) | No |

The finalize node exists so **every** terminal path computes ROI and attempts the openwindow write-back — v1 scattered this logic across service.py; one terminal node makes the guarantee uniform and testable.

**Alternative considered:** splitting analyze and execute into two graphs (dry-run graph, execution graph). Rejected — one graph with resume keeps approval state in the checkpointer (single source of truth) and makes the crash-resume proof meaningful; two graphs would need a hand-rolled handoff of RCA/dry-run state between them.

**Trade-offs:** AUTO execution inside analyze lengthens that endpoint (bounded: local tools + one LLM call already dominate); the graph is linear enough that LangGraph's fan-out features go unused — fine, they're orthogonal.

---

### D4: HITL — `interrupt()` + `AsyncSqliteSaver`, one state DB, sync durability

**Decision:** Pending approvals live in the LangGraph checkpointer; the queryable approval lifecycle lives in a mirror table (D9). Checkpointer: `AsyncSqliteSaver` from `langgraph-checkpoint-sqlite`, pointed at the **same SQLite file** as the RAG index and audit tables (`services/aiops-sentinel/state/sentinel.sqlite`, WAL mode). Durability is pinned as a module constant — `DURABILITY = "sync"` in `workflow.py`, used at **every** `ainvoke`/`aupdate_state` call site, never retyped at a call site — because LangGraph does not validate the value (probe-verified: `durability="bogus"` is accepted silently), and a typo would quietly degrade writes to async and evaporate the crash-resume guarantee this section sells. One graph test asserts the compiled invocation carries it. Sync is the right choice here: a pending approval is the product; losing it to a crash window is not acceptable, and throughput is irrelevant at this scale.

Why SQLite and not Postgres: sentinel had **zero** database dependencies in v1; PostgreSQL belongs to person-api's boundary (`person_api` DB). Pointing sentinel's checkpointer at person-api's database couples two services to one store and violates the boundary v1 kept clean. SQLite keeps the zero-Docker, single-machine, single-file-backup contract, survives restarts (the entire point — `InMemorySaver` would lose pending approvals on every restart and break the showcase), and the async variant is first-class.

Hard rules (each gets a test):

1. **Gate purity:** `policy_gate` re-executes from the top on resume (documented LangGraph behavior — code before `interrupt()` runs twice). The node is pure state-computation until the interrupt; the only pre-interrupt side effect is an **insert-if-absent** of the `approval_requests` row keyed by `thread_id` (`INSERT ... ON CONFLICT(thread_id) DO NOTHING`). `DO NOTHING`, never `DO UPDATE`: the row is created once and re-execution never mutates it. A `DO UPDATE` variant was considered and rejected by probe — it would reset `expires_at` to a fresh TTL on every resume (making the EXPIRED path below dead code) and resurrect rows already marked `EXPIRED`/`REJECTED`, overwriting the audit trail (`decided_at`, `approved_by`). All mutating tool calls live in `execute_remediation`, after the interrupt. The operation row (D14) follows the same rule — `INSERT ... ON CONFLICT(thread_id) DO NOTHING` against `operations.thread_id` (UNIQUE): one thread yields at most one operation, and gate re-execution never duplicates or mutates it.
2. **thread_id scheme:** `incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]}` — well under the 255-char PostgresSaver limit (defensive, since the saver may migrate), unique per incident instance, human-traceable. Generated by the `/analyze` handler and carried in `GraphState.thread_id` so nodes can reach it without a `RunnableConfig` parameter (immutable per thread; checkpointing it is harmless).
3. **Approval TTL:** `approval_requests.expires_at = created_at + SENTINEL_APPROVAL_TTL_MINUTES` (default 30). The TTL is enforced by the execute endpoint's claim UPDATE itself (`WHERE status='PENDING' AND expires_at > now`) — a claim against an expired row marks it `EXPIRED` (and its operation `EXPIRED`) and returns `EXPIRED` **without resuming the graph**. Expiry is checked against the DB row, never against the checkpoint or in-memory state. Prevents zombie approvals executed after context changed.
4. **Server-side authorization:** `execute_remediation`'s MCP tool re-validates the approval row (`status=APPROVED`, not expired, action matches the dry-run that was approved) before executing, and consults the operation record (D14) as well: a `SUCCEEDED` operation short-circuits with the recorded result (no second handler call), a live `EXECUTING` operation refuses the duplicate. The approval row guards *authorization*; the operation record guards *identity*. The graph's in-memory state is never trusted alone — defense in depth against a stale resume or a forged `/api/v1/execute` call.
5. **Checkpoint deserialization is strict-mode — injected at the saver constructor, not via the env var:** checkpoint blobs are msgpack-serialized, and a compromised checkpoint DB can achieve code execution during deserialization otherwise (CVE-2026-28277 / GHSA-g48c-2wqr-h844, Moderate), so the saver is constructed with an explicit strict serde — `AsyncSqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None))`, a SAFE_MSGPACK_TYPES-only allowlist. The vendor env var `LANGGRAPH_STRICT_MSGPACK=true` is NOT the control: langgraph 1.2.25 reads it into a module constant at import time (open issue langgraph#7847, still open — verified in the installed source), and the app imports the saver chain long before the lifespan runs, so a lifespan-time set is inert. The threat is narrower than D5's FTS5 one — an attacker must first write the SQLite file — but the checkpoint file now holds incident text across a restart-resume lifecycle (D9 puts it beside the audit tables), and a design that hardens everything else hardening nothing here would be inconsistent. One behavioral test asserts the strictness (a checkpoint blob carrying a disallowed type is refused on load by the injected strict saver); the choice is documented in `docs/dev/architecture.md`.

Resume contract:

```python
# resume from /api/v1/execute — AFTER the claim UPDATE landed (D9): the endpoint is
# the sole writer of the decision; the graph resume only carries the same value in.
decision = ApprovalDecision(approved=True, approved_by="dashboard", note=None)
result = await graph.ainvoke(Command(resume=decision.model_dump()),
                             config={"configurable": {"thread_id": thread_id}},
                             durability=DURABILITY)   # module constant, D4
```

The resume value is validated against `ApprovalDecision` by `interrupt(..., response_schema=ApprovalDecision)` **before commit** (D2): an invalid resume leaves the interrupt pending and the caller retries with a corrected value — and the corrected retry succeeds, which is exactly why `response_schema` is required rather than optional. `Interrupt.response_schema` is also surfaced to clients, so openwindow could render the approve form from the schema instead of hardcoding fields.

Thread retention: `SENTINEL_THREAD_RETENTION_DAYS` (default 7) — startup prunes checkpoint threads via `saver.adelete_thread` (the **sync** `delete_thread` raises when called from the event-loop thread — verified in `aio.py`), bounding checkpoint growth (research flagged unbounded per-thread growth; incident volume here makes it a non-issue, but the prune is three lines). The rule: a thread whose approval row is older than the window **and settled** (status != PENDING) is pruned; a PENDING thread is **never** pruned — it is a live human decision, and the restart-resume guarantee above covers it; a thread with no approval row at all (crashed before the gate) is pruned on the same age basis, since it can never resume into a decision.

**Alternative considered:** `InMemorySaver`. Rejected — restart loses pending approvals; the durability proof in certify would be impossible.

**Alternative considered:** approval state in openwindow's DB (Django model) with sentinel reading it cross-service. Rejected — splits the lifecycle across two stores; openwindow already mirrors status via HTTP (existing pattern), and the mirror-table design (D9) keeps sentinel self-contained while openwindow queries sentinel's API, not its files.

**Trade-offs:** SQLite single-writer concurrency — fine for localhost incident volume (writes are per-incident, serialized by the graph); the mirror table means approval state exists in two places (checkpointer = execution truth, table = query truth) — the insert-if-absent rule and the EXPIRED check keep them consistent, and tests assert it.

---

### D5: Runbook RAG — FTS5 lexical retrieval, verified citations, embedder escape hatch

**Decision:** Retrieval is **lexical**: SQLite FTS5 with `bm25()` ranking over markdown-section chunks. No embeddings in v2 — the server has no embedding model (verified), the corpus is small (4 runbooks / 95 lines today; growing to chaos signatures + resolved incidents keeps it in the low hundreds of chunks), and BM25 over an operational corpus with exact error signatures (`ConnectionPoolError`, `pg_sleep`, `TimeoutError`) is a strong matcher — signatures are lexical artifacts by nature.

**Corpus sources** (all indexed into one FTS5 table with provenance metadata):

| Source | Path | Refresh |
|---|---|---|
| Runbooks (migrated from v1 `runbooks/`, extended) | `aiops_sentinel/rag/runbooks/*.md` | content hash at startup |
| Chaos/failure signatures | generated from `chaos/` scenario definitions (name, injected fault, expected symptoms) | content hash at startup |
| Historical resolutions | openwindow incidents with status RESOLVED (existing dashboard/data endpoint; add pagination if needed) | on index build + `POST /api/v1/rag/reindex` |

**Chunking:** markdown `##`/`###` sections → chunk `{doc_id, section, body, source_kind, meta_json}`. Runbook frontmatter (`manual_triage_base_minutes`, plus new optional `risk_class`, `symptom_keywords`) is parsed into `meta_json` and also surfaced in the chunk text so BM25 can match on it.

**Citation contract (the plan's pillar A, made verifiable):** every chunk carries a stable `chunk_id` (`sha256(doc_id + section + body)[:16]`). `RCAResult.evidence_citations` must reference chunk ids; the graph **validates each citation** — id exists in the index AND the quoted span appears in the chunk body. Hallucinated or drifted citations drop the citation and halve confidence (logged); an RCA whose *only* runbook citations fail validation is downgraded to MANUAL_REVIEW. Trace-id citations pass through unchanged (v1 behavior). This turns "require RCAs to cite verified runbook chunks" from an honor system into a checked invariant — the certify CITATION PROOF section asserts it on live output.

**Corpus coverage is a checked precondition, not an assumption.** FTS5's unicode61 tokenizer keeps compounds whole — probe-verified that `'pool'` does **not** match text containing `ConnectionPoolError`, and vice versa — so a query tokenized from `error_signature` only hits runbook text containing the *same whole token*. And the current corpus does not uniformly contain the signatures: of v1's four runbooks, only `db_latency.md` carries literal `ConnectionPoolError`/`TimeoutError`/`pg_sleep` tokens; `pool_exhaustion.md` and `cache_staleness.md` contain zero signature-shaped tokens. A recall miss is **quiet** — it shows up as missing citations (zero-citation RCAs, which D8's default row now routes to MANUAL_REVIEW), not as bad citations. So: every runbook's chunk set must contain its canonical `error_signature` token(s) or ≥3 `symptom_keywords` — enforced as a corpus lint in `test_rag`/certify, and `symptom_keywords` is **seeded for every runbook** during Migration step 7 rather than left optional-per-runbook. The correlate node additionally emits snake_case↔CamelCase variants of the signature as query terms (cheap, stays inside the D5 sanitizer).

**Retriever interface — the escape hatch:**

```python
class Retriever(Protocol):
    async def search(self, query: str, filters: ChunkFilters, k: int = 5) -> list[RetrievedChunk]: ...

class Fts5Retriever(Retriever):   # v2 default — ORDER BY bm25 ASC; score = 1/(1+abs(bm25))
class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
# VectorRetriever + sqlite-vec: NOT built in v2 — but note sqlite-vec
# *installs anyway*: it is a hard transitive dep of langgraph-checkpoint-
# sqlite (unused native extension in the tree; documented so no reader
# concludes from "no vector search" that it is absent). The trigger below
# is what would finally put it to use.
# Trigger: corpus > ~200 chunks, OR certify's retrieval-eval sample shows
# lexical recall missing paraphrased queries. An embedding model must then be
# loaded on omlx — subject to the one-model-at-a-time constraint (D1).
```

Query construction: the correlate node builds the FTS5 MATCH expression from `error_signature + service + endpoint + top symptom terms` — but **never passes raw text to MATCH**. `error_signature` is derived from untrusted POSTed `error_detail` (D5 corpus-coverage lint above keeps it token-matchable), and FTS5 syntax characters crash the query (probe-verified on sqlite 3.51: `pg_sleep(5)` → `fts5: syntax error near "pg_sleep"` — and `pg_sleep` is literally one of this repo's chaos scenarios; `a"b` → unterminated string; a leading `-` parses as a column filter → `no such column`). This is a syntax hazard, not SQL injection — the MATCH string is a bound parameter parsed as FTS5 syntax — but the failure mode is a crash, which would violate never-5xx on the most common real-world inputs. The **sanitizer**: tokenize each term to word characters `[A-Za-z0-9_]`, double embedded quotes, phrase-quote each term, join with `OR` — **not `AND`**: an AND-join demands every term appear in one chunk, while the corpus coverage above is uneven (`pool_exhaustion.md` carries zero signature-shaped tokens), so AND would silently return empty result sets whenever a runbook lacks the literal signature — and zero retrieved chunks means zero citations, which D8 routes to MANUAL_REVIEW: a recall miss would stall the pipeline instead of degrading it. OR-join lets partial matches surface, and bm25 ranking still prefers documents containing **more** of the terms (the score sums per-term contributions), so full matches stay top-ranked. The snake_case↔CamelCase variants above only make sense under OR — under AND, adding a variant shrinks the result set. The porter tokenizer handles morphology. Hostile-signature fixtures (parenthesized calls, unbalanced quotes, leading `-`/`:`, the keywords `AND`/`OR`/`NOT`) are mandatory `test_rag` cases — sanitization is unchanged by the join choice: a hostile token is neutralized inside its quoted phrase, and an operator keyword only has meaning as the join operator *between* quoted terms. Scoring: `bm25()` returns **negative** values (more negative = better; `ORDER BY bm25 ASC`); normalize with `score = 1 / (1 + abs(bm25))` into 0..1 for display; `k=5` default, `SENTINEL_RAG_TOP_K`.

**Alternative considered:** vector search from day one. Rejected — no embedding model exists on the server, loading one competes with the chat model under the one-model constraint, and the corpus doesn't justify it. The Protocol + documented trigger keeps the door open without paying now.

**Alternative considered:** in-memory Python scoring (v1's keyword matcher). Rejected — FTS5 is stdlib-SQLite, zero new deps, gives real BM25 ranking, persistence, and inspectability (`sqlite3 sentinel.sqlite "select * from rag_chunks where rag_chunks match 'pool'"` is a debugging superpower v1 lacked).

**Trade-offs:** lexical retrieval misses paraphrase-only matches (mitigated by symptom_keywords frontmatter + the eval trigger above); openwindow HTTP fetch at index-build adds a startup dependency on :8003 — index build is best-effort (runbooks always index; incidents source degrades to empty with a warning, never blocks startup — and the degradation stays visible via `/health`'s `rag_index_by_source`, not just the startup log).

---

### D6: Tools — one typed registry, MCP adapter, in-process client as the only invocation path

**Decision:** Every operational capability is defined **once** in an in-process registry: a Pydantic input model, a Pydantic output model, a handler, and metadata (`risk_class`, `requires_approval`, `side_effects`). Two consumers, one definition:

1. **The graph** invokes tools through the official MCP SDK's in-process client — `Client(mcp_server, raise_exceptions=True)` — so agent-side tool calls traverse the real tool contract (schema validation, `is_error` results, structured content) with zero wire overhead.
2. **External MCP hosts** (Claude Desktop/Code, Cursor, an ops team's agent) connect over streamable HTTP to the same server, mounted into sentinel's FastAPI app via the SDK's documented pattern.

This is the proportionality answer to the research's Q8 verdict: MCP inside a trusted boundary is overhead *if it forces a second code path*; here it forces none, because the single path goes through the protocol anyway. The showcase value (external hosts can drive remediation tooling with typed contracts) comes free, and the v1 divergence disease (unmounted ninja `api.py` duplicating ingest until it rotted) is structurally impossible — there is nothing to duplicate.

**Tool inventory** (contracts in Interfaces; handlers pseudocode in Implementation Detail):

| Tool | Kind | Risk | Approval | Notes |
|---|---|---|---|---|
| `get_trace_context(trace_id)` | read | none | no | incident-history + raw-log context; span retrieval deferred (D13) |
| `get_service_telemetry(service)` | read | none | no | pool/cache counters from person-api's telemetry endpoints (`/api/v1/telemetry/pool`, `/api/v1/telemetry/cache` — verified present); `recent_5xx` from openwindow incident history (same source as `list_recent_incidents`) |
| `query_runbook(query, k)` | read | none | no | thin wrapper over the D5 retriever |
| `list_recent_incidents(window_seconds)` | read | none | no | openwindow history for correlation |
| `build_dry_run(action, target)` | prepare | low | no | pure payload construction; whitelisted actions only |
| `execute_remediation(action, target, approval_id)` | mutate | low/high per action | **yes** | re-validates the approval row server-side (D4 rule 4) **and owns the operation record (D14)**: idempotency short-circuit, write-ahead `EXECUTING`, timeout → `UNKNOWN`; whitelist enforced *inside* the tool (`flush_cache`, `reset_pool`; anything else → `ToolError`) — never trusts the graph |

**Reconcile handlers (D14, pinned):** the two whitelisted mutating actions each declare a `reconcile(operation)` handler on their registry entry — `flush_cache` proves outcomes against person-api's cache telemetry, `reset_pool` against its pool telemetry (the `/api/v1/telemetry/{cache,pool}` endpoints `get_service_telemetry` reads — verified present, D6 table). Each handler compares a live snapshot against the frozen dry run's expected post-state; counters that cannot distinguish outcomes return `None` (unknown) rather than invented proof. Certification exercises one live (D12's RECONCILE PROOF).

> The plan's original `record_execution(record)` audit tool is **removed in D14**: attempts are written inside `execute_remediation`'s operation transaction, and a second tool writing execution records would be a parallel writer to the same records — the divergence disease D6 exists to prevent. External hosts read operations via `GET /api/v1/operations`; they do not write audit rows.

**Mounting** (verified pattern from the SDK docs — the two gotchas are handled explicitly):

```python
# aiops_sentinel/mcp/adapter.py
mcp_server = MCPServer("sentinel-ops")          # official SDK v2 (mcp==2.3.0)
# registry → @mcp_server.tool() wrappers generated at import time;
# type hints/Pydantic models produce the input schema; docstrings the description.

# aiops_sentinel/api.py (lifespan + routes)
@asynccontextmanager
async def lifespan(app):
    # session_manager is lazy and raises RuntimeError unless
    # streamable_http_app() already ran (mcp 2.3.0 lowlevel/server.py).
    # The app construction below runs at import, before lifespan starts, so
    # the order is safe — never touch session_manager earlier (health probe,
    # refactor). "The line everyone forgets" is the run() itself: Mount
    # disables sub-app lifespan.
    async with mcp_server.session_manager.run():
        ...
        yield

app = FastAPI(routes=[
    # sentinel's own routes FIRST (Mount("/", ...) matches everything):
    *[Route(r, ep, methods=[m]) for r, ep, m in api_routes],
    # the endpoint lands at /mcp via the SDK default streamable_http_path="/mcp"
    # on the inner app; Mount("/", ...) passes the full path through.
    # Mount("/mcp", ...) would double-prefix: /mcp 404s and the endpoint lands
    # at /mcp/mcp. Mount at "/", never at "/mcp".
    Mount("/", app=mcp_server.streamable_http_app()),
])
```

`streamable_http_app()` is **localhost-only by default** (421 for non-localhost `Host`) — exactly the security posture the v1 review demanded (M1); no `transport_security` allowlist is configured in v2, so the default stands. `MCP-Protocol-Version` header routing means one mount serves both protocol eras; no legacy handling is written.

**Trust boundary, stated plainly:** the localhost default restricts *which hosts* may connect, not *which local processes* — any program on this machine can reach the mount and call `execute_remediation`. That is the accepted posture for a single-user dev box: the trust boundary is "anyone with a shell on this machine", and the mutating tool's real guard is the server-side approval-row re-validation (D4 rule 4), not the network. If sentinel ever binds beyond loopback, a `transport_security` allowlist plus token auth become mandatory before the mount goes up — a documented trigger, not an assumption.

Dependencies: `mcp==2.3.0` + `mcp-types==2.3.0` (exact pin — SDK moves fast: 2.0→2.3 in nine weeks; re-check before any bump). Hard extras it brings: `sse-starlette`, `python-multipart`, `pyjwt[crypto]`, `opentelemetry-api`, `httpx2>=2.10` — all clean against FastAPI 0.165/Starlette 1.10 on Python 3.12 (verified pin-by-pin in the research report).

**Alternative considered:** standalone MCP server process (the plan's `mcp/server.py` + networked `mcp/client.py`). Rejected — a fourth process to launch, monitor, and port-map; the graph would talk over the wire to itself; failure modes multiply for zero isolation benefit (same machine, same trust domain, same deploy). The mounted-server design gives the same external contract without the process.

**Alternative considered:** plain function calls in the graph, MCP adapter as a pure exposure layer (two paths). Rejected — divergence risk; v1 has the scar tissue to prove it.

**Trade-offs:** in-process `Client` wraps tool errors as `is_error` results instead of raising (the node must inspect `result.is_error` and route to fallback — handled in the node contract); the MCP SDK's fast minor-version cadence means quarterly re-checks; `pyjwt`/`sse-starlette` ride along unused.

---

### D7: `complete_structured` — the only path to the LLM

**Decision:** One wrapper function mediates every LLM call. It uses protocol-level structured output — `response_format: {"type": "json_schema", "strict": true}` (verified working against omlx/Qwen4) — then Pydantic-validates the parsed content as a second layer, then allows exactly one repair retry. The strict target is **`LLMRCAOutput`**, not `RCAResult` (Data Model): server-owned fields (`verified`, `fallback`, `fallback_reason`) are absent from the schema the model fills, and `RCAResult.from_llm` attaches them — a strict schema forces the model to fill every property, so any server-owned field in the target is a field the model must fabricate. LLMRCAOutput is a strict subset of the shape the omlx probe verified (fewer properties, no nullable ones), so the strict-mode verification carries over; the live integration path exercises the real target end-to-end. Any failure at any layer raises `LLMUnavailable`, which every node maps to its documented fallback. **Never-5xx becomes structural:** v1's H2 (`choices[0]` IndexError) and M9 (greedy `\{.*\}` regex spanning multiple JSON blocks) are both eradicated because the wrapper is the only code that touches the HTTP response, and it catches the full exception surface.

```python
# aiops_sentinel/llm/client.py
class LLMUnavailable(Exception):
    """The wrapper's only exception. reason feeds RCAResult.fallback_reason (D7/I-2)."""
    def __init__(self, reason: Literal["llm_unavailable", "timeout", "validation_failed"]):
        self.reason = reason
        super().__init__(reason)

class StructuredLLM(Protocol):
    async def complete_structured(self, schema: type[ModelT], messages: list[Message],
                                  temperature: float = 0.0) -> ModelT: ...

class QwenStructuredLLM:
    """Sole LLM entry point — the doc-wide name for it is complete_structured
    (D7 heading, mermaid, migrations all use it; the injected protocol exposes
    it as the complete_structured method). Raises LLMUnavailable on any failure —
    never raises transport/parse/index errors to callers."""
    async def complete_structured(self, schema, messages, temperature=0.0) -> ModelT:
        # 1. POST {QWEN_BASE_URL}/chat/completions with:
        #      model=settings.QWEN_MODEL, temperature (greedy default: v1's
        #      determinism-for-dedupe rationale still holds),
        #      response_format={"type":"json_schema","json_schema":{
        #          "name": schema.__name__, "strict": True,
        #          "schema": schema.model_json_schema()}}
        # 2. except (APIError, ConnectError, OSError, httpx errors, IndexError)
        #      -> raise LLMUnavailable("llm_unavailable")
        #    asyncio.TimeoutError              -> LLMUnavailable("timeout")
        # 3. parse content as JSON; empty choices / empty content
        #      -> LLMUnavailable("llm_unavailable")
        # 4. schema.model_validate_json(content)
        #    on ValidationError AND attempt == 0: append a repair message
        #      ("Previous output failed validation: {errors}. Respond with JSON
        #       matching the schema exactly.") and retry once
        #    on second failure -> LLMUnavailable("validation_failed")
```

Fallback behavior per node (preserving v1's degrade-don't-fail philosophy, now with honest labels):

- `diagnose_rca` on `LLMUnavailable` → `RCAResult(root_cause="llm_unavailable", confidence=0.0, dry_run_action="manual_review", fallback=True, fallback_reason=exc.reason, evidence_citations=trace_citations(state))` — HTTP 200, `fallback: true`, exactly as v1's contract. The fallback RCAResult is constructed server-side; the strict target (LLMRCAOutput) is never involved on this path.
- The repair retry doubles worst-case RCA latency; `SENTINEL_LLM_TIMEOUT_SECONDS` (default 30) bounds each attempt, and the analyze route's total budget stays 30s fire-and-forget compatible (person-api's reporter doesn't wait).

`temperature=0` default is kept — greedy decoding is what makes RCA text byte-stable for openwindow's dedupe window (v1's clever, cheap solution; unchanged).

**Alternative considered:** keep v1's extraction-with-regex + validation. Rejected — json_schema strict is verified working, and a protocol-guaranteed schema beats a post-hoc scanner; the repair retry covers the residual non-compliance cases the probe suggests are rare (the model even self-reported `insufficient_context` gracefully).

**Alternative considered:** tool-calling (function-calls API) instead of response_format for structured output. Rejected — response_format with Pydantic is simpler to validate and already proven on this server; tool-calling's benefit (mid-generation retrieval) has no use case here.

**Trade-offs:** strict json_schema support is verified on Qwen4 only — if the operator swaps to Qwen3.8 and strict mode misbehaves there, the wrapper degrades to parse+validate (steps 3–4 still catch everything); worth one certify run per model (D12 records the model id for exactly this reason).

---

### D8: Policy engine — AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW

**Decision:** A pure function of the RCA — action, confidence, fallback flag, citation-validation state — plus the action whitelist (risk class from registry metadata), evaluated in `policy_gate`. No I/O, no LLM, no randomness — deterministic given state, which is what makes the gate's re-execution-on-resume safe (D4 rule 1) and the certify HITL proof deterministic. One condition is **not gate-evaluable** and is enforced upstream (row 4's note): the validator *drops* failed citations, so the gate cannot distinguish "every runbook citation failed" from "never cited" — `diagnose_rca` forces `dry_run_action="manual_review"` at validation time, and the gate's first match for such an RCA is the whitelist row.

| Condition (first match wins) | Outcome |
|---|---|
| action not in whitelist (`flush_cache`, `reset_pool`) | `MANUAL_REVIEW` |
| action == `reset_pool` (risk HIGH — affects shared pool state) | `APPROVAL_REQUIRED` |
| RCA fallback (`fallback=True`) | `MANUAL_REVIEW` |
| all runbook citations failed validation (D5 downgrade rule; zero citations is not "all failed") | `MANUAL_REVIEW` — **enforced upstream** (see note below): arrives at the gate as row 1 |
| confidence < `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` (default 0.6), post-D5 halving | `APPROVAL_REQUIRED` |
| whitelisted low-risk action, confidence ≥ threshold, **and ≥1 verified runbook citation** | `AUTO` |
| otherwise — any state the rows above do not match | `MANUAL_REVIEW` (fail-safe default) |

The `AUTO` row requires **at least one verified runbook citation**, and the table ends in an explicit fail-safe default. Both close the zero-citation hole: D5 halves confidence only when citations *fail validation*, and zero citations means nothing to validate — under the vacuous reading of "citations valid" (all zero of them pass), a degenerate model response (`citations: []`, confidence 0.9) would `AUTO`-execute `flush_cache` with zero evidence, violating pillar A; under the strict reading, the row would not match and the first-match-wins table had no stated fall-through. Now an RCA citing no runbook chunk — sloppy or degenerate — lands in `MANUAL_REVIEW` via the default row, never `AUTO`. `test_policy` asserts it: `RCAResult(confidence=0.9, evidence_citations=[])` → `MANUAL_REVIEW`.

Ordering is semantic, not stylistic — but for one row, not two. Row 3 (fallback) must be evaluated **before** the confidence threshold: a fallback RCA reports confidence 0.0, and if the threshold row came first it would swallow the fallback into `APPROVAL_REQUIRED`, contradicting D7 (fallback → manual_review). Row 4 no longer depends on ordering: it is enforced upstream (note above), so an all-citations-failed RCA arrives at the gate as row 1 regardless of where row 4 sits in the table — the row stays because it is D5's downgrade rule stated where policy is read, with its enforcement point in `diagnose_rca`. Partial citation failure is deliberately not a row: D5 drops the failed citations and halves confidence, and since confidence ≤ 1.0 the halved value is always < 0.6, so the threshold row turns it into `APPROVAL_REQUIRED` — the arithmetic does the work without a special case.

Risk classes are declared per action in the registry metadata (D6), overridable per-incident never — v2 keeps policy in code+settings, not in corpus frontmatter (runbook frontmatter carries `risk_class` only as a *hint surfaced to the approver*, never as a routing input; the approver sees "runbook says: high risk" next to the approve button).

The gate writes the `approval_requests` row (**insert-if-absent** — D4 rule 1) for APPROVAL_REQUIRED outcomes with `expires_at`; AUTO outcomes synthesize an approval row `status=AUTO_APPROVED, approved_by="policy"` so `execute_remediation`'s server-side check (D4 rule 4) has a uniform thing to validate. One lifecycle, one table, every execution authorized by a row.

**Alternative considered:** LLM-judged risk. Rejected — determinism is a certification requirement; a policy that changes when the model changes is not a policy.

**Alternative considered:** v1's behavior (everything awaits human approval). Rejected per the plan's explicit auto-execute intent — but note the default threshold (0.6) is calibrated so the reference demo still exercises the approval path most of the time; operators who want v1's posture set the threshold to 1.1 (which is also certify's deterministic-approval trick, D12).

**Trade-offs:** hardcoded risk classes mean adding an action requires a code change — correct for a whitelist philosophy; the threshold knob means certify and demo postures diverge by config, which the evidence block must record.

---

### D9: Durable approval + execution store (replaces v1's in-memory list)

**Decision:** Two SQLite tables in the same `sentinel.sqlite` file (DDL in Data Storage): `approval_requests` (lifecycle: PENDING → APPROVED/REJECTED/EXPIRED/ACKNOWLEDGED, plus AUTO_APPROVED) and the execution store — originally specced here as a single `executions` table, **evolved by D14 into the `operations` + `execution_attempts` pair** (the durable record of *what was decided* separates from the record of *each time it was tried*). This replaces v1's unbounded in-memory `_executions` list (M4) with something bounded by retention, durable across restarts, queryable for the dashboard, and attributable (thread_id, model, approval chain).

- `GET /api/v1/executions` keeps its v1 response shape **exactly** (certify.py queries it as execution proof) with additive fields only (`execution_id`, `thread_id`, `mode`, `model`, `trace_id`, `action`, `target`, `duration_ms`; D14 adds `operation_id`, `attempt_no`, `request_id`). Additive-only is a compatibility contract, tested.
- Retention: `SENTINEL_EXECUTION_RETENTION_DAYS` (default 30) — startup prune of all three tables; checkpoint threads pruned per D4's thread-retention rule (settled rows only — never a PENDING thread).
- The dry-run payload is stored structured (JSON column) and logged **length-capped** (v1 echoed unvalidated payloads into logs; M4's second half).
- Writes happen in `policy_gate` (approval row + operation row, both insert-if-absent — never decision transitions), in `/api/v1/execute` (the **sole writer of approval decisions**: claim-style conditional UPDATE `PENDING → APPROVED/REJECTED WHERE expires_at > now`; plus guarded `EXPIRED` marking when a claim misses an expired row), and in `execute_remediation` (guarded operation transitions + one attempt row per handler invocation — D14). No transition has two writers: a decision is claimed exactly once, and the gate's resume **verifies** the claim instead of writing it. All writes are single-statement transactions; SQLite WAL mode for reader concurrency with the dashboard's poll.

**Alternative considered:** keep executions in checkpoint state only. Rejected — checkpoint state is not queryable for listing/filtering without savers' internals, and certify's `/api/v1/executions` contract needs a plain table.

**Trade-offs:** two stores again (checkpoint + tables), same consistency story as D4's mirror — idempotent transitions + status-checked writes + tests.

---

### D10: ROI v2 — real counters, approval-wait time, checked write-back

**Decision:** ROI computation moves to `finalize` and uses inputs that v1 could not measure:

- `manual_base_minutes` — from the cited runbook's frontmatter (v1 mechanism, kept), summed per cited doc (capped: top citation only, avoiding double-count).
- `agent_seconds` — graph wall time (state timestamps).
- `approval_wait_seconds` — `decided_at - created_at` from the approval row. **New in v2 and only possible because approvals are durable** — "time a human took to approve" is the dominant term in real AIOps ROI and v1's in-memory design couldn't attribute it.
- `distinct_error_signatures` / `distinct_services` — **computed by the correlate node from the actual correlation window** (v1 hardcoded both to 1, so the ROI adjustment terms could never fire — M9). Adjustment formula keeps v1's shape but now receives real values.

Write-back to openwindow `POST /api/v1/incidents/{id}/roi` **checks the response status** (v1 fired and ignored — silent divergence, M9): one retry on 5xx/transport failure, then a structured log line + `roi.writeback_status: "failed"` in the analyze response. ROI is never a reason to 5xx.

**Alternative considered:** measuring ROI in openwindow (it owns incident state). Rejected — the graph owns agent time and approval lifecycle; openwindow would need the raw timestamps anyway. Write-back keeps openwindow's existing `/roi` endpoint contract untouched.

**Trade-offs:** approval_wait is only measurable for the APPROVAL_REQUIRED path (AUTO executions report 0 — correct, not missing).

---

### D11: Packaging, deletion pass, and cross-cutting v1 fixes

**Decision — sentinel package:** `services/aiops-sentinel/aiops_sentinel/` (flat nested package, matching openwindow's `apps/openwindow/openwindow/` convention). The plan's `src/aiops_sentinel/` is rejected: the repo has no per-service `pyproject.toml`, services ride on `sys.path` (chaos's `pythonpath = ../services/person-api` is the existing pattern), and a `src/` dir without packaging metadata adds friction, not safety. Renaming away from `app/` also **eliminates the `app`-collision hazard** between person-api and sentinel when both roots are on one test path (verified: v1 has two different `app/` packages; v2's combined integration tests would make `import app` ambiguous).

Layout (plan §4 adapted):

```text
services/aiops-sentinel/
├── aiops_sentinel/
│   ├── config.py            # Settings (BaseSettings — v1 sentinel had none;
│   │                        #   person-api's pattern adopted, config drift fixed)
│   ├── api.py               # FastAPI app, routes, lifespan (session_manager.run,
│   │                        #   preflight, index build, retention prune)
│   ├── graph/
│   │   ├── state.py         # GraphState + all Pydantic schemas
│   │   ├── nodes.py         # the five node functions
│   │   └── workflow.py      # StateGraph assembly, conditional edges, compile
│   ├── llm/
│   │   ├── client.py        # StructuredLLM protocol + QwenStructuredLLM (D7)
│   │   └── preflight.py     # model-served check (D1)
│   ├── rag/
│   │   ├── index.py         # chunking, FTS5 build/refresh, Fts5Retriever,
│   │   │                    #   citation validation, Embedder protocol
│   │   └── runbooks/        # migrated + extended corpus
│   ├── tools/
│   │   ├── registry.py      # ToolDef: pydantic in/out, handler, metadata
│   │   ├── handlers.py      # tool implementations (whitelist lives here)
│   │   └── mcp_adapter.py   # MCPServer generation from registry (D6)
│   ├── store/
│   │   ├── db.py            # sqlite connection, WAL, migrations (plain DDL)
│   │   ├── approvals.py     # approval_requests CRUD + insert-if-absent writes
│   │   └── operations.py    # operations + execution_attempts CRUD, guarded status
│   │                        #   transitions, startup retention sweep (D9/D14),
│   │                        #   reconcile (D14) — no separate executions module:
│   │                        #   D14's pair replaces v1's single-table shape
│   ├── policy.py            # D8 decision table (pure)
│   ├── roi.py               # D10 computation + checked write-back
│   └── cli.py               # python -m aiops_sentinel (analyze/reindex/approvals)
├── state/                   # sentinel.sqlite (gitignored)
├── tests/                   # test_graph, test_rag, test_tools_mcp, test_hitl,
│   │                        #   test_api_contract, test_policy
└── pytest.ini               # pythonpath entry updated for the package rename
```

**Decision — deletion pass (same milestone set, separate commit):**

- sentinel: delete `app/`, `engine/` (gen-1 `rca_engine.py` + orchestrator generation), `main.py` sample-data CLI (replaced by `cli.py` reading real event files), `Correlator`-era dead classes. Runbooks migrate, not duplicate.
- openwindow (v1's M6): delete unmounted `incidents/api.py` (ninja), two hello-world `main.py` stubs, five empty package stubs (`notify/`, `explain/`, `context/`, `providers/`, `state/`), legacy Groq `random.choice` executor + `ai/llm_client.py`, `default_app_config` (removed in modern Django), stale `docs/architecture.md` (describes a different system).
- root: drop the 7 unused deps (`smolagents`, `ddgs`, `bs4`, `slowapi`, `rich`, `python-dateutil`, `alembic` — all verified zero-import in v1); fix the stale scenario count in `chaos/test_chaos_harness.py`'s docstring ("all 6 scenarios" → 7 — the count lives in the docstring, not in `chaos/pytest.ini`) while touching it.

**Decision — cross-cutting v1 fixes (small, in-scope because v2 touches all three services' contracts):**

- **person-api H3:** `statement_timeout` set engine-wide via asyncpg `connect_args` — `server_settings={"statement_timeout": str(int(DB_QUERY_TIMEOUT * 1000))}`. The conversion is specified because the units differ: `DB_QUERY_TIMEOUT` is a float in **seconds** (`1.0`), while asyncpg/PostgreSQL take **milliseconds** — the default becomes `"1000"`, and a bare `"1.0"` would be read as 1ms and time out every query. The guard now covers real queries, not just `/test/db-delay`. The `/test/db-delay` route keeps its explicit `asyncio.wait_for` semantics. Runbook/docs corrected to match reality either way.
- **person-api M3:** `/test/*` routes and `get_test_exporter()` mount only when `OTEL_TEST_MODE`/`TESTING` is set (single gate in the router factory); production route table carries no fault-injection endpoints.
- **All services M1:** explicit `127.0.0.1` binds in every launch path, runner, and documented command (openwindow's `api_runner.py` moves off `0.0.0.0:8000` — it also collides with the LLM port by this repo's own convention, v1's M2 — to `127.0.0.1:8003` via settings); person-api CORS wildcard-with-credentials narrowed to the openwindow origin (or dropped — the dashboard is same-machine server-rendered polling, verify no cross-origin consumer exists before removing).

**Alternative considered:** keep `app/` naming for minimal diff. Rejected — the collision hazard is real for v2's cross-service tests, and the rewrite touches every import anyway.

**Trade-offs:** the deletion pass is the largest single commit; it lands before feature work so the new code starts from a clean baseline (order in Migrations).

---

### D12: Testing & certification strategy

**Decision:** The zero-mock claim is **scoped in writing from day one** (v1's M7 lesson): `integration/` and `certify.py` are mock-free by construction (real subprocesses, real HTTP, real PG, real LLM, real checkpointer file, real MCP protocol in-process). Unit tests may inject deterministic doubles — but via **protocol injection** (a `StructuredLLM` stub passed to the graph factory), not `unittest.mock.patch` of internals. Everything a test doubles is a constructor argument; no test reaches into privates (v1's `_semaphore._value` telemetry pattern is banned).

Test areas (philosophy prose in Testing Philosophy):

- **Graph unit:** build graph per test, fresh `AsyncSqliteSaver` on a tmp file each time (the documented LangGraph testing pattern — fresh checkpointer prevents state leakage), stub LLM, assert state transitions and routing for every policy branch.
- **HITL lifecycle:** invoke → assert interrupted → claim+resume approved → executed; claim+resume rejected → REJECTED; acknowledge a PENDING row → ACKNOWLEDGED with the graph never resumed and the incident untouched (F3); resume with no claimed decision → defensive EXPIRED (no handler invocation); **restart-resume**: exit the saver context, reopen the same SQLite file, resume — the durability proof, unit-level.
- **Gate purity:** assert `policy_gate` side effects are idempotent under forced re-execution (call the node body twice with the same state; row count unchanged).
- **Operation record (D14):** crash-window sweep (`EXECUTING` at boot → `UNKNOWN`), timeout → `UNKNOWN` → reconcile → retry (`attempt_no=2`, same `operation_id`), idempotent short-circuit on a `SUCCEEDED` operation (philosophy prose in Testing Philosophy).
- **Tools/MCP:** every tool through `Client(mcp_server, raise_exceptions=True)` in-process — real schema validation, real `is_error` paths (bad action, missing approval, expired approval); one read-only tool also exercised over the HTTP mount (streamable-http app via httpx ASGI transport... no — real uvicorn on an ephemeral port, localhost; the mount is the product under test).
- **RAG:** temp SQLite, real FTS5; chunk-id stability; citation validation accepts real quotes and rejects hallucinated ids/quotes; index refresh on content-hash change; **OR-join recall** — a partial-term query returns the chunk whose runbook lacks some terms (an AND-join would return nothing on uneven corpus coverage, D5), and the full-match chunk outranks the partial one (`ORDER BY bm25 ASC` is doing its job).
- **API contract:** ASGITransport against the real app with stub LLM; analyze request/response shape frozen against person-api's error-reporter expectations; `/api/v1/executions` v1-shape compatibility test (additive-fields-only assertion).
- **Integration (unchanged posture):** real chaos injection → real analyze → real approvals via HTTP → execution evidence from `/api/v1/executions`; citation trace-ids equal scraped OTel trace ids (v1's proof, kept).
- **certify.py v2:** preflight adds (a) `QWEN_MODEL` served check with the available-models listing, (b) langgraph-trio lockstep check (imports + version echo), (c) MCP mount health. New evidence sections: **HITL PROOF** (deterministic by running certify with `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` — config, not a mock — forcing APPROVAL_REQUIRED for a real injected incident, then approve → EXECUTED), **CITATION PROOF** (every cited chunk id in live RCA output exists and quotes match), **MCP CONTRACT PROOF** (in-process + HTTP calls of each read tool), **RECONCILE PROOF** (F1 — after a real mutating execution on the injected fault, `POST /api/v1/operations/{id}/reconcile` runs the action's declared handler against **live** person-api telemetry and the verdict is derived from that snapshot, not invented: `flush_cache` reconciles through `/api/v1/telemetry/cache` end-to-end). Verdict block records the model id (D1) and the threshold used.

**Trade-offs:** stub-LLM unit tests mean RCA *quality* is only verified live — that's inherent, and certify's live sections exist precisely for it; the HTTP-mount test needs a real uvicorn (slower, flake-prone under contention) — bounded to one test, ephemeral port.

---

### D13: Observability boundary

**Decision:** Sentinel remains internally untraced in v2 (v1's M8, accepted as scope). What v2 adds: `trace_id`/`request_id` propagate through graph state into every structured log line and every store row (incidents, operations, attempts, approvals all carry `trace_id` — attempts carry their own per-invocation trace/request ids, D14 — cross-service correlation by key, no span backend needed); tool invocations log `{tool, risk, approval_id, duration_ms, is_error}`. The `get_trace_context` tool returns incident-history context (openwindow records + raw log) and **explicitly documents** that person-api span retrieval is deferred.

**Deferred with trigger:** OTel spans in sentinel when (a) RCA latency attribution across LLM/retrieval/tools becomes a debugging need, or (b) multi-hop tracing beyond one service is demoed. `mcp` already pulls `opentelemetry-api` (D6), so wiring spans later needs no new dependency — the trigger, not the packages, is the gate.

**Alternative considered:** full OTel in sentinel for v2. Rejected — the reference's thesis is the loop and the proofs, not the tracing topology; one untraced hop in a three-hop pipeline is documented honestly (M8's resolution) rather than half-built.

**Trade-offs:** debugging a bad RCA means reading structured logs + store rows instead of a trace waterfall — acceptable at incident volumes of a reference system.

---

### D14: Durable Operation Record — separating "did the action complete?" from "where is the workflow?"

**Decision:** Every decided remediation gets an **operation record**: a durable row in `operations` (DDL in Data Storage) holding the **immutable action definition** (action, target, incident, the dry-run payload frozen at decision time, risk class, model), **references to its authorizing approval** (`approval_requests.thread_id`) **and evidence** (citations, trace/request ids), a unique **idempotency key**, a lifecycle **status**, and **separate execution-attempt records** in `execution_attempts` — one row per actual handler invocation. The operation is created by `policy_gate` via insert-if-absent on `thread_id` (D4 rule 1 extended to this table), so it exists for both AUTO and APPROVAL_REQUIRED paths, **before any side effect**.

**Why a second record when checkpoints already exist:** LangGraph checkpoints and the operation record answer different questions, and neither can substitute for the other:

| Question | Owner | Failure mode if you rely on the other |
|---|---|---|
| "Where is the workflow? Which node paused, which resume value arrived?" | LangGraph checkpointer | Checkpoint state is not queryable for listing/audit, dies with thread pruning (D4 retention), and a crash between side effect and checkpoint write loses the *outcome* while workflow state still says "pending" |
| "Did the external business action actually complete?" | Operation record | A checkpoint's last write is the workflow's last *committed position* — a timeout mid-handler leaves no checkpoint evidence of what happened to the target |

The execute path therefore treats the operation record as authoritative for business outcome: it is written **before** the side effect (write-ahead `EXECUTING`), and the checkpoint remains workflow bookkeeping only. A crash between the two writes leaves the operation `EXECUTING` — provably ambiguous — never silently "pending".

**Identity across retries and restarts:** `operation_id` (`op-{uuid4hex}`) is the stable identity of one approved action. `thread_id`, `trace_id`, and `request_id` are *attributes of attempts*, not of identity: a workflow restart resumes the same thread but may carry a fresh trace; a retry is a new attempt under the same operation. `idempotency_key` is UNIQUE and defaults to `operation_id` — duplicate execute requests (double-clicked approve, retried POST, replayed MCP call) resolve to the same operation and can never produce a second handler invocation once one is settled.

**Operation status machine** — guarded single-statement transitions (`UPDATE ... WHERE operation_id = ? AND status IN (allowed)`; the D4 status-checked-write philosophy; terminal rows are never resurrected):

```mermaid
stateDiagram-v2
  [*] --> PENDING: policy_gate (insert-if-absent)
  PENDING --> REJECTED: claim approved=false (gate verifies on resume)
  PENDING --> EXPIRED: claim past TTL (endpoint marks; never resumes)
  PENDING --> ACKNOWLEDGED: operator acknowledge — takeover recorded, never executes
  PENDING --> EXECUTING: attempt starts (write-ahead, before side effect)
  EXECUTING --> SUCCEEDED: handler confirmed
  EXECUTING --> FAILED: definitive failure (no side effect occurred)
  EXECUTING --> UNKNOWN: timeout / crash mid-call (outcome unproven)
  UNKNOWN --> SUCCEEDED: reconcile proves applied (operator trigger)
  UNKNOWN --> EXECUTING: retry after reconcile proves NOT applied (operator)
  FAILED --> EXECUTING: operator retry (new attempt, same operation)
  SUCCEEDED --> [*]
  REJECTED --> [*]
  EXPIRED --> [*]
  ACKNOWLEDGED --> [*]
```

**Timeout → UNKNOWN → reconcile; never blind-retry.** The **mutating** handler invocation is wrapped in `SENTINEL_TOOL_TIMEOUT_SECONDS` (default 10) — read handlers are not wrapped: a hung diagnostic read must never masquerade as an unproven mutation. A timeout means the side effect *may or may not have landed*: recording `FAILED` would invite a retry that double-flushes or double-resets; recording `SUCCEEDED` would hide a failure. It records `UNKNOWN` on both attempt and operation, and stops. Resolution is **reconciliation against the authoritative target**: each mutating action declares a `reconcile(operation) → {applied: bool | None, evidence}` handler on its registry entry that queries the target's own state — in v2 **both** whitelisted actions declare one: `flush_cache` reconciles against person-api's cache telemetry, `reset_pool` against its pool telemetry (the `/api/v1/telemetry/{cache,pool}` endpoints `get_service_telemetry` reads — verified present, D6); each handler compares a live snapshot against the frozen dry run's expected post-state. `applied=True` → `SUCCEEDED`; `applied=False` → retry allowed (new `attempt_no`, same operation); `None` (target unreachable or state uninterpretable) → stays `UNKNOWN`, flagged `MANUAL_REVIEW` on the dashboard, and **no automatic retry is ever issued**. A mutating action with no declared handler makes every timeout permanently MANUAL_REVIEW — the honest floor: sentinel does not invent observability the target does not expose (neither v2 action is such a tool; the registry contract keeps the no-handler case defined for future ones). **Both steps are operator-initiated — there is no timer and no automatic retry, ever**: `POST /api/v1/operations/{id}/reconcile` and `POST /api/v1/operations/{id}/retry` (Interfaces), or the CLI `reconcile` / `retry` subcommands. The guards are status-based (reconcile: `UNKNOWN` only; retry: `FAILED`, or `UNKNOWN` with a stored `not_applied` verdict) plus the authorization check on `approval_ref` (`APPROVED`/`AUTO_APPROVED`).

**Crash detection at startup:** operations left `EXECUTING` at boot (the process died mid-side-effect) are swept to `UNKNOWN` by a lifespan startup pass — the same ambiguity class as a timeout, resolved by the same reconciliation path. This is the "workflow restart" case: the reopened store finds the operation, its attempts, and its unproven outcome intact.

**Retry semantics:** a retry is a new `execution_attempts` row (`attempt_no + 1`, same `operation_id`), permitted only from `FAILED` or from `UNKNOWN` after reconciliation proves non-application. `SUCCEEDED` short-circuits every later invocation with the recorded result — the idempotency contract the `idempotency_key` exists to enforce. `REJECTED`/`EXPIRED`/`ACKNOWLEDGED` are terminal: re-approving a dead incident is a new analysis, hence a new thread and a new operation.

**Relationship to D9 / APIs:** D9's single `executions` table is superseded by this pair. `/api/v1/executions` keeps its frozen v1 field set and now reads `execution_attempts` (additive `+operation_id, +attempt_no, +request_id`); REJECTED/EXPIRED/MANUAL_REVIEW outcomes — which v1 wrote as execution rows — live on the operation and are served by new read-only `GET /api/v1/operations` / `GET /api/v1/operations/{operation_id}`. The executions listing narrows semantically to *actual handler invocations*; the operations endpoint is the superset. The narrowing is deliberate and tested.

**Alternative considered:** operation state inside checkpoint state only. Rejected — not queryable for the dashboard/certify, pruned with the thread, and it cannot outlive the thread it was created in (a retry after thread pruning would lose the record of what the action did to the target).

**Alternative considered:** one row per remediation whose status spans decision + attempts + outcome (v1's shape). Rejected — it conflates three lifecycles (approval decision, handler invocation, business outcome) in one mutable row, which is exactly what makes "did it actually run?" unanswerable after a crash mid-write.

**Alternative considered:** Postgres for operations. Rejected — same boundary argument as D4: sentinel's durable state stays in its own SQLite file; person-api's database is not sentinel's store.

**Trade-offs:** one more table pair and a startup sweep to maintain; the reconcile contract pushes a little complexity into the registry (each mutating tool declares whether it can prove its outcome); `UNKNOWN` operations accumulate visibly on the dashboard when targets cannot be queried — which is the point: an unproven action should stare at the operator, not vanish into a retry loop.

---

## Data Storage

One SQLite file per sentinel instance: `services/aiops-sentinel/state/sentinel.sqlite` (WAL mode; gitignored; single connection pool via `store/db.py`). LangGraph's checkpointer creates its own tables in this file via `AsyncSqliteSaver` + `.setup()` — those are owned by the SDK and not described here. Application tables:

```sql
-- DDL: aiops_sentinel/store/db.py (plain statements, run at startup if absent;
-- no migration framework — v1 lesson: schema is young, DDL-in-code is honest.
-- Escape hatch: the first column change bumps PRAGMA user_version and adds an
-- explicit ALTER TABLE migration guarded by it — CREATE TABLE IF NOT EXISTS
-- silently skips changed DDL, so it cannot evolve a table on its own.)

CREATE TABLE IF NOT EXISTS rag_docs (
    doc_id      TEXT PRIMARY KEY,              -- stable slug: runbook filename,
                                               --   chaos scenario name, or
                                               --   incident:{fingerprint}
    source_kind TEXT NOT NULL CHECK (source_kind IN
                   ('runbook','chaos_signature','incident_resolution')),
    content_hash TEXT NOT NULL,                -- sha256 of source; staleness check
    indexed_at   TEXT NOT NULL                 -- ISO-8601 UTC
);

CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks USING fts5(
    chunk_id   UNINDEXED,                      -- sha256(doc_id+section+body)[:16]
    doc_id     UNINDEXED,
    section    UNINDEXED,
    body,                                       -- ranked text
    meta_json  UNINDEXED,                      -- frontmatter, symptom keywords
    tokenize = 'porter unicode61'              -- stemming + unicode word-splitting;
);                                             -- verified on host sqlite 3.51.0
-- Index rebuilt wholesale when any content_hash changes (corpus is small;
-- drop-and-reinsert beats incremental diffing at this scale).

CREATE TABLE IF NOT EXISTS approval_requests (
    thread_id     TEXT PRIMARY KEY,            -- incident-{fp16}-{uuid8} (<255 chars)
    incident_fp   TEXT NOT NULL,               -- sha256(service|signature|endpoint)[:16]
    service       TEXT NOT NULL,
    action        TEXT NOT NULL,               -- whitelisted action name
    target        TEXT NOT NULL,
    risk_class    TEXT NOT NULL CHECK (risk_class IN ('low','high')),
    confidence    REAL NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('approval','auto')),
    status        TEXT NOT NULL CHECK (status IN
                   ('PENDING','APPROVED','REJECTED','EXPIRED','ACKNOWLEDGED','AUTO_APPROVED')),
    trace_id      TEXT,
    created_at    TEXT NOT NULL,
    expires_at    TEXT,                        -- PENDING only
    decided_at    TEXT,
    approved_by   TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approval_requests(status);

CREATE TABLE IF NOT EXISTS operations (
    operation_id    TEXT PRIMARY KEY,          -- op-{uuid4hex} — stable identity (D14)
    idempotency_key TEXT NOT NULL UNIQUE,      -- defaults to operation_id; dedupes
                                               --   retries/replays (D14)
    thread_id       TEXT NOT NULL UNIQUE,      -- originating thread; also the gate's
                                               --   insert-if-absent key (D4 rule 1)
    incident_fp     TEXT NOT NULL,
    service         TEXT NOT NULL,
    action          TEXT NOT NULL,             -- immutable: written once, never updated
    target          TEXT NOT NULL,             -- immutable
    risk_class      TEXT NOT NULL CHECK (risk_class IN ('low','high')),
    dry_run_json    TEXT NOT NULL,             -- immutable: frozen at decision time
    model           TEXT NOT NULL,             -- QWEN_MODEL at decision time (D1 evidence)
    approval_ref    TEXT NOT NULL,             -- approval_requests.thread_id that
                                               --   authorizes this operation
    evidence_json   TEXT,                      -- citations + trace/request ids at decision
    status          TEXT NOT NULL CHECK (status IN
                   ('PENDING','EXECUTING','SUCCEEDED','FAILED','UNKNOWN','REJECTED','EXPIRED','ACKNOWLEDGED')),
    trace_id        TEXT,                      -- last seen; attempts carry their own
    created_at      TEXT NOT NULL,
    decided_at      TEXT,                      -- approval decision time
    settled_at      TEXT,                      -- terminal-status time
    reconcile_json  TEXT,                      -- last reconciliation result (D14)
    reconciled_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_operations_status ON operations(status);
CREATE INDEX IF NOT EXISTS idx_operations_thread ON operations(thread_id);

CREATE TABLE IF NOT EXISTS execution_attempts (
    attempt_id      TEXT PRIMARY KEY,          -- att-{uuid4hex}
    operation_id    TEXT NOT NULL,             -- FK-by-convention to operations
    attempt_no      INTEGER NOT NULL,          -- 1-based per operation
    thread_id       TEXT NOT NULL,             -- thread that ran this attempt (may
                                               --   differ from the first after restart)
    trace_id        TEXT,                      -- per-attempt trace id — the reason the
    request_id      TEXT,                      --   operation has its own identity (D14)
    mode            TEXT NOT NULL CHECK (mode IN ('auto','approved')),
    status          TEXT NOT NULL CHECK (status IN ('STARTED','SUCCEEDED','FAILED','UNKNOWN')),
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    duration_ms     INTEGER,
    result_json     TEXT,
    error           TEXT,
    roi_json        TEXT                       -- filled by finalize, latest attempt
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_op_no ON execution_attempts(operation_id, attempt_no);
CREATE INDEX IF NOT EXISTS idx_attempts_op ON execution_attempts(operation_id);
-- Retention prune (startup): DELETE WHERE started_at < now - SENTINEL_EXECUTION_RETENTION_DAYS
--   (same predicate for approval_requests.created_at and operations.settled_at).
--   Checkpoint threads (D4): a settled (non-PENDING) approval row older than
--   SENTINEL_THREAD_RETENTION_DAYS drops its thread via saver.adelete_thread;
--   PENDING threads are never pruned (live human decision — restart-resume covers it).
-- Startup sweep (D14): operations left EXECUTING at boot -> UNKNOWN (crash mid-side-
--   effect); resolved via the reconciliation path, never by blind retry.
```

**Timestamp convention (one format, one writer):** every `TEXT` timestamp column stores UTC as `YYYY-MM-DDTHH:MM:SS.mmmZ` — millisecond precision, explicit `Z` — produced by a single `utc_now_text()` helper and parsed back by a single `parse_utc()` helper. Mixed formats (naive ISO, epoch ints, offset-bearing strings) are the classic source of expiry-comparison bugs; `expires_at` against `now` gets one writer, one parser, one format, asserted in tests.

No PostgreSQL changes for sentinel (person-api keeps `person_api`; openwindow keeps its SQLite/`DJANGO_DB_URL` story untouched).

---

## Data Structures

All Pydantic v2 (`pydantic>=2.12` satisfies both langgraph and mcp pins). Input and output schemas are separate types throughout.

```python
# ---- graph state (Pydantic; validated on resume — D2) ----

class IncidentEvent(BaseModel):
    """v1 normalizer output shape — preserved byte-compatible."""
    service: str
    endpoint: str | None = None
    error_signature: str
    error_type: str | None = None
    timestamp: datetime
    trace_id: str | None = None
    request_id: str | None = None
    raw_log: str | None = Field(default=None, max_length=8000)
    fingerprint: str            # sha256(service|signature|endpoint)[:16]

class Correlation(BaseModel):
    window_events: int
    distinct_error_signatures: int   # REAL values — M9 fix
    distinct_services: int           # REAL values — M9 fix
    related_incident_fps: list[str] = []

class RetrievedChunk(BaseModel):
    chunk_id: str
    doc_id: str
    section: str
    body_excerpt: str            # first 240 chars, for prompt + display
    score: float                 # normalized 0..1 (bm25-derived)
    source_kind: Literal["runbook", "chaos_signature", "incident_resolution"]
    meta: dict[str, Any] = {}

class LLMCitation(BaseModel):
    """Strict json_schema target for a citation — exactly what the LLM can know.
    The LLM cites retrieved chunks only (the prompt carries chunk ids + body
    excerpts); trace/log citations are server-side. diagnose_rca maps each to
    Citation(kind="chunk", ..., verified=False)."""
    ref: str                     # chunk_id of a retrieved chunk
    quote: str                   # verbatim substring of the chunk body

class LLMRCAOutput(BaseModel):
    """Strict json_schema target — the LLM must produce exactly this shape (D7).
    Server-owned fields are ABSENT by design: `verified` (citation validation,
    D5), `fallback`, `fallback_reason` (degraded state). A strict schema forces
    the model to fill every property — it cannot honestly produce those, so it
    fabricates them, and a hallucinated `fallback: true` or `verified: true`
    would ride through untouched. RCAResult.from_llm attaches them server-side."""
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_citations: list[LLMCitation] = []
    dry_run_action: Literal["flush_cache", "reset_pool", "manual_review"]
    reasoning: str = Field(max_length=2000)
    roi_inputs: dict[str, float] = {}     # e.g. {"est_manual_minutes": 90}

class Citation(BaseModel):
    kind: Literal["trace", "chunk", "log"]
    ref: str                     # trace_id | chunk_id | log line ref
    quote: str | None = None     # required kind=="chunk": substring of chunk body
    verified: bool = False       # set by citation validation (D5), never by the LLM

class RCAResult(BaseModel):
    """Server-side RCA model: LLMRCAOutput's fields plus server-attached ones.
    Built via from_llm(out) after complete_structured, or constructed directly
    on the fallback path. NOT a json_schema target — that is LLMRCAOutput."""
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_citations: list[Citation] = []
    dry_run_action: Literal["flush_cache", "reset_pool", "manual_review"]
    reasoning: str = Field(max_length=2000)
    roi_inputs: dict[str, float] = {}     # e.g. {"est_manual_minutes": 90}
    fallback: bool = False                # server-attached — the LLM never sets it
    fallback_reason: Literal["llm_unavailable", "timeout", "validation_failed"] | None = None

    @classmethod
    def from_llm(cls, out: LLMRCAOutput) -> "RCAResult":
        """Server attaches what the LLM cannot know: verified=False on every
        chunk citation (validate_citations flips only the ones that pass D5),
        fallback=False, fallback_reason=None. The fields do not exist on the
        strict target, so a model cannot inject a degraded or pre-verified
        state."""
        return cls(root_cause=out.root_cause, confidence=out.confidence,
                   evidence_citations=[Citation(kind="chunk", ref=c.ref, quote=c.quote,
                                                verified=False)
                                       for c in out.evidence_citations],
                   dry_run_action=out.dry_run_action, reasoning=out.reasoning,
                   roi_inputs=out.roi_inputs, fallback=False, fallback_reason=None)

class PolicyDecision(BaseModel):
    mode: Literal["AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW"]
    risk_class: Literal["low", "high"] | None = None
    reasons: list[str] = []

class ApprovalInterruptPayload(BaseModel):
    """What interrupt() surfaces to the API/openwindow."""
    thread_id: str
    operation_id: str                # D14 — the operation this approval authorizes
    incident_fp: str
    service: str
    action: str
    target: str
    risk_class: str
    confidence: float
    rca_summary: str              # root_cause + reasoning excerpt
    citations: list[Citation]
    dry_run: dict[str, Any]
    expires_at: datetime

class ApprovalDecision(BaseModel):
    """The resume value — validated pre-commit via interrupt(response_schema=...) (D2/D4)."""
    approved: bool
    approved_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)

class AcknowledgeRequest(BaseModel):
    """POST /api/v1/approvals/{thread_id}/acknowledge request (review round F3)."""
    acknowledged_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)

class AcknowledgeResponse(BaseModel):
    """Lifecycle outcome — always 200 for valid requests; never resumes the graph."""
    status: Literal["ACKNOWLEDGED", "NOT_FOUND", "ALREADY_DECIDED", "EXPIRED"]
    detail: str = ""

class DryRunPayload(BaseModel):
    action: str
    target: str
    preview: dict[str, Any]       # what would change; JSON-serializable
    reversible: bool
    approval_id: str | None = None   # thread_id of the authorizing row

class OperationRecord(BaseModel):
    """Durable record of one decided remediation (D14). The action-definition fields
    are immutable — written once at policy_gate; only status/reconcile fields change."""
    operation_id: str                # op-{uuid4hex} — stable across retries/restarts
    idempotency_key: str             # UNIQUE; defaults to operation_id
    thread_id: str
    incident_fp: str
    service: str
    action: str
    target: str
    risk_class: Literal["low", "high"]
    dry_run: DryRunPayload           # frozen at decision time
    model: str
    approval_ref: str                # approval_requests.thread_id that authorizes
    evidence: dict[str, Any] = {}    # citations + trace/request ids at decision time
    status: Literal["PENDING", "EXECUTING", "SUCCEEDED", "FAILED",
                    "UNKNOWN", "REJECTED", "EXPIRED", "ACKNOWLEDGED"]
    trace_id: str | None = None
    created_at: datetime
    decided_at: datetime | None = None
    settled_at: datetime | None = None
    reconcile: dict[str, Any] | None = None
    reconciled_at: datetime | None = None

class ExecutionRecord(BaseModel):
    """One handler invocation (D14) — the row /api/v1/executions reads. v1's field
    set is preserved; the operation linkage is additive. Decision-level outcomes
    (REJECTED/EXPIRED) live on OperationRecord, never here."""
    execution_id: str                # att-{uuid4hex}
    operation_id: str                # additive (D14)
    attempt_no: int                  # additive (D14) — 1-based per operation
    thread_id: str
    incident_fp: str
    action: str
    target: str
    mode: Literal["auto", "approved"]
    status: Literal["STARTED", "SUCCEEDED", "FAILED", "UNKNOWN"]
    dry_run: DryRunPayload | None = None
    result: dict[str, Any] | None = None
    model: str
    trace_id: str | None = None      # per-attempt
    request_id: str | None = None    # additive (D14) — per-attempt
    started_at: datetime
    finished_at: datetime | None = None
    duration_ms: int | None = None

class RoiReport(BaseModel):
    manual_base_minutes: float
    agent_seconds: float
    tool_seconds: float
    approval_wait_seconds: float
    distinct_error_signatures: int
    distinct_services: int
    time_saved_minutes: float
    adjustment_factors: dict[str, float] = {}
    writeback_status: Literal["ok", "failed", "not_attempted"] = "not_attempted"

class GraphState(BaseModel):
    """The graph's typed state. Nodes return partial updates (dicts)."""
    thread_id: str                         # D4 rule 2 — set by the /analyze
                                           # handler; immutable per thread; nodes
                                           # reach it without a RunnableConfig param
    incident: IncidentEvent
    correlation: Correlation | None = None
    retrieved_chunks: list[RetrievedChunk] = []
    rca: RCAResult | None = None
    policy: PolicyDecision | None = None
    approval: ApprovalDecision | None = None    # populated on resume
    operation_id: str | None = None             # D14 — pointer to the operations row;
                                                #   set by policy_gate, read by the
                                                #   execute path; the record itself is
                                                #   fetched from the store, not carried
    dry_run: DryRunPayload | None = None
    incident_id: str | None = None               # openwindow incident id — v1's exact
                                                 #   form (stringified int); set by the
                                                 #   best-effort ingest at the end of
                                                 #   diagnose_rca, None when ingest
                                                 #   failed (tracker visibility degrades,
                                                 #   the analysis never does)
    execution: ExecutionRecord | None = None
    roi: RoiReport | None = None
    degraded: bool = False                      # any fallback engaged
```

**API schemas** (separate types from state — never reused; full definitions here, Interfaces keeps only endpoint prose):

```python
# ---- analyze (request is the byte-compatibility contract) ----

class AnalyzeRequest(BaseModel):
    """POST /api/v1/analyze request — the EXACT field set person-api's
    SentinelErrorReporterMiddleware posts (services/person-api/app/error_reporter.py
    _build_event, verified against source). All fields optional: v1's normalizer
    tolerated missing keys (defaults, synthetic trace ids) and v2 keeps that
    tolerance. The compatibility contract is the field set, asserted in
    test_api_contract against the reporter's test fixture.
    correlate derives IncidentEvent.endpoint / .error_signature / .error_type
    from these fields (path -> endpoint; exception name in error_detail ->
    signature) — the state model's richer shape is derived, never posted."""
    service: str = "person-api"
    method: str | None = None            # e.g. "GET"
    path: str | None = None              # e.g. "/api/v1/workers"
    status_code: int | None = None
    timestamp: str | None = None         # ISO-8601; malformed -> 400 (v1 behavior)
    request_id: str | None = None
    trace_id: str | None = None          # absent/blank -> synthetic trace (v1)
    span_id: str | None = None           # v2 carries it; span retrieval deferred (D13)
    error_detail: str | None = None      # "TimeoutError: ..." — signature source

# v1 also accepted raw log TEXT bodies (a curl convenience with no production
# consumer — the reporter always posts JSON). v2 is JSON-only: an acceptance
# narrowing, not a contract change for the reporter. Raw-text input, if ever
# needed, belongs to the CLI, not the HTTP surface.

class ApprovalSummary(BaseModel):
    required: bool
    expires_at: datetime | None = None

class AnalyzeResponse(BaseModel):
    """POST /api/v1/analyze response. v1's envelope ({incident_id, ingested,
    duplicate, rca: {...}, roi}) is REPLACED, not preserved — the only consumer
    is person-api's fire-and-forget reporter, which logs the status code and
    never parses the body (verified: error_reporter.py reads resp.status_code
    only); ingest state is observable out-of-band (openwindow incidents + the
    operations endpoint). v1's incident_id is kept as an additive field because
    it is the correlation handle certify and the dashboard cite."""
    analysis_id: str                     # = thread_id (incident-...)
    incident_id: str | None = None       # v1 field kept: openwindow incident id
                                         #   (null when ingest failed)
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = ""                  # RCAResult.reasoning; "" on fallback
    citations: list[Citation]            # verified flags set by D5 validation
    recommended_action: str              # dry_run_action
    dry_run: DryRunPayload | None = None # built at diagnose_rca iff action != manual_review
                                         #   (null only for MANUAL_REVIEW); frozen into the
                                         #   operation at the gate (D14)
    policy_mode: Literal["AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW"]
    approval: ApprovalSummary | None = None       # non-null iff APPROVAL_REQUIRED
    execution: ExecutionRecord | None = None       # non-null iff AUTO (inline)
    fallback: bool = False
    fallback_reason: Literal["llm_unavailable", "timeout", "validation_failed"] | None = None
    roi: RoiReport
    degraded: bool = False               # any fallback engaged

# ---- execute (the one breaking contract; openwindow flips in step 5) ----

class ExecuteRequest(BaseModel):
    """POST /api/v1/execute request — replaces v1's {incident_id, dry_run_payload}."""
    thread_id: str = Field(min_length=1)
    approved: bool
    approved_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)

class ExecuteResponse(BaseModel):
    """Lifecycle outcome — always 200 for valid requests (never-5xx)."""
    status: Literal["EXECUTED", "REJECTED", "EXPIRED",
                    "ALREADY_DECIDED", "NOT_FOUND", "IN_PROGRESS"]
    operation_id: str | None = None      # additive (D14)
    operation_status: Literal["PENDING", "EXECUTING", "SUCCEEDED", "FAILED",
                              "UNKNOWN", "REJECTED", "EXPIRED", "ACKNOWLEDGED"] | None = None
    execution: ExecutionRecord | None = None
    detail: str = ""

# ---- read models ----

class ApprovalItem(BaseModel):
    """GET /api/v1/approvals item — what the dashboard's approval queue renders."""
    thread_id: str
    service: str
    action: str
    risk_class: Literal["low", "high"]
    confidence: float                    # post-D5 halving, 0..1
    rca_summary: str                     # root_cause + reasoning excerpt, capped
    citations: list[Citation]
    dry_run: DryRunPayload
    runbook_risk_hint: str | None = None # runbook frontmatter risk_class — shown
                                         #   to the approver, never a routing input (D8)
    expires_at: datetime
    created_at: datetime
    # additive (review round 2026-12-04): terminal-decision fields the decision-
    # history view renders — the PENDING queue ignores them
    status: Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED",
                    "ACKNOWLEDGED", "AUTO_APPROVED"] = "PENDING"
    decided_at: datetime | None = None
    approved_by: str | None = None
    note: str | None = None

class ExecutionRead(BaseModel):
    """GET /api/v1/executions row — v1's field set FROZEN (certify contract) +
    additive fields. v1 rows were {incident_id, status: "executed", timestamp,
    dry_run: true} (v1 never really executed; dry_run was always true). v2 maps:
    incident_id <- attempt.incident_fp; timestamp <- started_at; dry_run=false
    (v2 executes for real); status carries attempt-level values. The frozen
    contract is the FIELD SET, not the values — asserted in test_api_contract."""
    # v1 fields (frozen)
    incident_id: str
    status: str                          # STARTED | SUCCEEDED | FAILED | UNKNOWN
    timestamp: str
    dry_run: bool = False
    # additive (v2 + D14)
    execution_id: str
    thread_id: str
    mode: Literal["auto", "approved"]
    model: str
    trace_id: str | None = None
    operation_id: str                    # D14
    attempt_no: int                      # D14
    request_id: str | None = None        # D14
    action: str
    target: str
    duration_ms: int | None = None
```

---

## Interfaces

### REST API — aiops-sentinel (:8001, bind 127.0.0.1)

**`POST /api/v1/analyze`** — request shape **byte-compatible with v1** (person-api's error reporter is unchanged). The example below is the reporter's actual payload, verified against `error_reporter.py::_build_event` — the full schema with constraints is `AnalyzeRequest` in Data Structures:

```jsonc
// exactly what SentinelErrorReporterMiddleware posts on a 5xx
{ "service": "person-api", "method": "GET", "path": "/api/v1/workers",
  "status_code": 503, "timestamp": "2026-12-04T12:00:00+00:00",
  "request_id": "req-42", "trace_id": "abc123...", "span_id": "span-7",
  "error_detail": "TimeoutError: connection pool exhausted after 5s" }
```

Response (`AnalyzeResponse` — full definition in Data Structures):

| Field | Type | Notes |
|---|---|---|
| `analysis_id` | str | = thread_id (`incident-...`) — correlates everything downstream |
| `root_cause`, `confidence`, `reasoning` | str/float/str | from `RCAResult`; on fallback: `"llm_unavailable"`, 0.0 |
| `citations` | `Citation[]` | trace + chunk citations, `verified` flags set |
| `recommended_action` | str | `dry_run_action` |
| `dry_run` | `DryRunPayload \| null` | built at diagnose_rca when `dry_run_action != "manual_review"`; null only for MANUAL_REVIEW. Frozen into the operation at the gate (D14) |
| `policy_mode` | `"AUTO" \| "APPROVAL_REQUIRED" \| "MANUAL_REVIEW"` | **new** |
| `approval` | `{required: bool, expires_at: str \| null} \| null` | **new**; non-null only when APPROVAL_REQUIRED |
| `execution` | `ExecutionRecord \| null` | **new**; non-null only for AUTO (executed inline) |
| `fallback`, `fallback_reason` | bool / enum-or-null | `fallback` keeps v1 semantics; `fallback_reason` additive: `llm_unavailable` \| `timeout` \| `validation_failed` (D7) |
| `roi` | `RoiReport` | v2 shape (D10) |
| `degraded` | bool | any fallback engaged |

Errors: **never 5xx for bad input or LLM failure** (D7); 422 only for schema-invalid request bodies; 503 only if the service itself failed preflight-level checks (settings invalid). Response time budget: 30s (person-api's fire-and-forget timeout unchanged).

**`POST /api/v1/execute`** — **breaking change from v1** (openwindow's approval queue — the sole decision surface; the v1 approve view is retired — flips in the same commit):

```jsonc
// Request (ExecuteRequest)
{ "thread_id": "incident-a1b2c3d4e5f60718-9f0e1d2c",
  "approved": true, "approved_by": "dashboard", "note": "looks safe" }

// Response (ExecuteResponse) — lifecycle outcome, always 200 for valid requests
{ "status": "EXECUTED | REJECTED | EXPIRED | ALREADY_DECIDED | NOT_FOUND | IN_PROGRESS",
  "operation_id": "op-...",          // additive (D14)
  "operation_status": "PENDING | EXECUTING | SUCCEEDED | FAILED | UNKNOWN | REJECTED | EXPIRED",
  "execution": ExecutionRecord | null,
  "detail": "human-readable" }
```

`POST /api/v1/execute` is the **sole writer of approval decisions** — a claim-style transition, one conditional statement:

```sql
-- claim: lands only against a live, unexpired PENDING row
UPDATE approval_requests
   SET status = :APPROVED_or_REJECTED, decided_at = :now,
       approved_by = :approved_by, note = :note
 WHERE thread_id = :thread_id AND status = 'PENDING' AND expires_at > :now
```

One row affected → the decision is recorded; the endpoint then resumes the thread (`Command(resume=...)`, D4) and the gate **verifies** the claimed row — it never re-decides. Zero rows → one follow-up read disambiguates, and in every such branch the graph is NOT resumed: no row → `NOT_FOUND`; PENDING but past `expires_at` → the endpoint marks the row `EXPIRED` and its operation `EXPIRED` (guarded, D14 — now settled, hence retention-prunable) and answers `EXPIRED`; already `APPROVED`/`REJECTED`/`AUTO_APPROVED` → `ALREADY_DECIDED` (a second dashboard click or a replayed POST can never decide twice). Expiry is thus enforced by the claim itself, against the DB row — never against the checkpoint or in-memory state (D4 rule 3). The operation record remains the authority for *outcome* (D14): re-executing a `SUCCEEDED` operation returns `ALREADY_DECIDED` with the recorded attempt attached, and a live `EXECUTING` operation returns `IN_PROGRESS` rather than starting a second handler invocation.

**`GET /api/v1/executions`** — v1 response shape **frozen** (certify contract), additive fields only: `+execution_id, +thread_id, +mode, +model, +trace_id, +action, +target, +duration_ms` (v2) and `+operation_id, +attempt_no, +request_id` (D14) — the full set is `ExecutionRead` in Data Structures. Rows are now `execution_attempts` — one per actual handler invocation; REJECTED/EXPIRED/MANUAL_REVIEW outcomes (which v1 wrote as rows) live on the operation and are served by the operations endpoint below. Status values are attempt-level (`STARTED`/`SUCCEEDED`/`FAILED`/`UNKNOWN`); the frozen contract is the **field set**, asserted in tests. Query params kept; `+status`, `+since`, `+operation_id` optional filters.

**`GET /api/v1/operations`** — **new** (D14, read-only): `?status=PENDING|EXECUTING|UNKNOWN|...` filter → `OperationRecord[]` with attempt summaries; `GET /api/v1/operations/{operation_id}` → operation + full `execution_attempts` list + last reconciliation result. The dashboard's reconciliation queue reads `?status=UNKNOWN`; certify may cite either endpoint as execution evidence.

**`POST /api/v1/operations/{operation_id}/reconcile`** — **new** (D14, operator trigger — the only one; nothing reconciles on a timer): runs the mutating tool's declared `reconcile(operation)` handler against the authoritative target and records the verdict through guarded transitions — `applied=true` → operation `SUCCEEDED` (settled, recorded evidence); `applied=false` → operation stays `UNKNOWN` but becomes **retry-eligible** (verdict stored); `applied=null` (target unreachable, state uninterpretable, or the tool declared no handler) → stays `UNKNOWN`, dashboard flag stands. Response `200`: `{operation: OperationRecord, verdict: "applied" | "not_applied" | "unknown", evidence: {...}, reconciled_at}`. Guards: unknown id → `404`; operation not in `UNKNOWN` → `409` with the current status (terminal rows are never resurrected — D14's guarded-transition philosophy).

**`POST /api/v1/operations/{operation_id}/retry`** — **new** (D14, operator trigger): re-invokes the **frozen action** through the same in-process tool handler (single invocation path — D6), writing a new `execution_attempts` row (`attempt_no + 1`, same `operation_id`); the handler runs synchronously (local/fast, same budget as inline AUTO execution) — this is a store-level re-invocation, **not** a graph resume (the thread of a settled operation has already terminated). Guards: status must be `FAILED`, or `UNKNOWN` **with** a stored `not_applied` reconciliation verdict; plus the authorization check — `operations.approval_ref` must point at an `approval_requests` row whose status is `APPROVED` or `AUTO_APPROVED` (D8 synthesizes `AUTO_APPROVED` for AUTO mode, so every decided operation has one). The approval TTL does **not** gate retries: the operation record authorizes the retry, not the approval window (D14 — the operation record guards *identity*). Response `200`: `{operation: OperationRecord, attempt: ExecutionRecord}` — the attempt's outcome lives in `operation.status` (`SUCCEEDED`/`FAILED`/`UNKNOWN`), so a retry that fails again is a 200 with the updated record, not an error; unknown id → `404`; guard violation → `409` with the reason.

**`GET /api/v1/approvals`** — **new** (openwindow dashboard poll): `?status=PENDING` → `ApprovalItem[]` (full definition in Data Structures — includes `runbook_risk_hint`, the frontmatter risk shown to the approver, D8). Ordered by `created_at` asc. **Extended (review round F2):** `status` accepts a comma-separated list of `approval_requests` statuses; the decision-history view polls `?status=REJECTED,EXPIRED,ACKNOWLEDGED` (settled rows rendered from the additive terminal fields on `ApprovalItem`); the default remains `PENDING`.

**`POST /api/v1/approvals/{thread_id}/acknowledge`** — **new** (review round F3, operator trigger): records that the operator handled the incident manually — "already fixed / not worth it" — without approving execution. Runs the same guarded conditional claim as the execute endpoint (`PENDING → ACKNOWLEDGED WHERE thread_id matches AND expires_at is in the future`); the claim landing writes `decided_at`, `acknowledged_by`, `note` and its operation (if already created by the gate) moves to `ACKNOWLEDGED`. **It never resumes the graph** — the interrupted thread stays parked in the checkpointer until its TTL sweep; expiry after acknowledge is a no-op on an already-terminal row. Response `200` with `AcknowledgeResponse`: `ACKNOWLEDGED` on a landed claim; `NOT_FOUND` unknown id; `ALREADY_DECIDED` row not PENDING (any terminal status returned with the current one in `detail`); `EXPIRED` PENDING-but-past-TTL (row marked EXPIRED, outcome `EXPIRED`, handler never invoked). `422` only for malformed bodies; never-5xx like every other endpoint. The execute endpoint remains the **sole writer of approve/reject claims** — acknowledge is a separate, narrower writer that can only move a row to a third terminal state and has no execution semantics.

**`GET /health`** — extended: `{status, model, model_served: bool, graph: "ok", mcp_mounted: bool, rag_chunks: int, rag_index_by_source: {"runbooks": int, "chaos": int, "incidents": int}, pending_approvals: int, operations_unknown: int}`. `rag_index_by_source` gives per-source chunk counts — D5's best-effort index degradation stays visible here, not just in the startup log. `operations_unknown` counts operations awaiting reconciliation (D14) — a non-zero value is a visible state, not a silent one.

**`POST /api/v1/rag/reindex`** — **new**, operator trigger; rebuilds corpus from all three sources (D5); returns `{docs, chunks, sources_failed: []}`. Best-effort per source.

### MCP tools (mounted at `/mcp`, streamable HTTP, localhost-only; also in-process for the graph)

| Tool | Parameters (Pydantic-validated) | Returns | Risk / approval |
|---|---|---|---|
| `get_trace_context` | `trace_id: str` | `{trace_id, related_incidents: IncidentFp[], raw_log_excerpts: str[], note: "span retrieval deferred"}` | read |
| `get_service_telemetry` | `service: str` | `{service, pool: {...}, cache: {...}, recent_5xx: int}` (pool/cache from person-api's `/api/v1/telemetry/{pool,cache}`; recent_5xx from openwindow incident history) | read |
| `query_runbook` | `query: str, k: int = 5` | `RetrievedChunk[]` | read |
| `list_recent_incidents` | `window_seconds: int = 3600` | `{incidents: [{fp, service, signature, status, ts}]}` | read |
| `build_dry_run` | `action: Literal["flush_cache","reset_pool"], target: str` | `DryRunPayload` (non-mutating preview) | prepare / low |
| `execute_remediation` | `action: Literal["flush_cache","reset_pool"], target: str, approval_id: str` | `ExecuteToolResult` = `{status: "EXECUTED"\|"FAILED"\|"UNKNOWN"\|"ALREADY_SUCCEEDED", operation_id, operation_status, detail, duration_ms, attempt}` — `attempt` is the attempt-row dict the tool wrote inside its operation transaction (the node validates it into `ExecutionRecord` for state; it never re-reads the store) — **server-side re-validates the approval row and owns the operation record (D14): idempotency short-circuit, write-ahead `EXECUTING`, timeout → `UNKNOWN`; non-whitelisted action → `ToolError`** | mutate / required |

**Every tool's return annotation is a Pydantic model** (`ExecuteToolResult`, `DryRunPayload`, `TelemetrySnapshot`, …) — never a bare `dict`. Probe-verified on the pinned SDK: a bare `-> dict` annotation yields `structured_content=None` **even on success**, while a Pydantic-annotated return yields the top-level model dump — the node's `model_validate(res.structured_content)` is only correct because of this. The annotation *is* the output schema; there is no second source of truth.

`record_execution` is removed (D14) — attempts are written inside `execute_remediation`'s operation transaction; a separate audit-write tool would be a second writer to the same records.

Tool errors surface as `is_error=True` results with the `ToolError` message readable by the model/caller (SDK v2 semantics) — and **`structured_content` is `None` on error results** (probe-verified), so nodes inspect `result.is_error` first and route to a lifecycle outcome; they never validate `structured_content` off an error result, and never raise through the graph. The design's own idempotency-conflict path (a live `EXECUTING` operation → `ToolError`) routes through this branch: a double-approve race produces a lifecycle outcome, not a crash (Implementation Detail's `execute_remediation` node shows the branch; `test_tools_mcp` owns the regression).

### openwindow changes (:8003)

- **approve view + the incident-list Approve button — retired in the flip commit (task 5.5), the approval queue is the sole decision surface:** the v1 view (`incidents/<id>/approve/`) cannot build v2's `ExecuteRequest` — it is keyed by incident id while `ExecuteRequest` is keyed by `thread_id`, and nothing links the two: openwindow's `Incident` has no thread column (nor a fingerprint column), and Sentinel's `ApprovalItem` carries no incident id. Rather than add a migration to feed a redundant surface, the queue takes the job: its items carry `thread_id`, and the proxy POSTs the v2 body server-side. The v1 view's contract is dead anyway — it posts the old callback body, so the contract flip (task 5.5, "both flip together") retires it in the same commit; the template's per-incident Approve button goes with it, and the incident list becomes read-only (status + ROI). v1's optimistic `APPROVED`-first transition dies with it: in v2 the approval audit lives in Sentinel's `approval_requests` row (D9), not in the incident's status field.
- **dashboard**: existing poll pattern gains a second source via a **new Django proxy view** (`/dashboard/approvals/`) that server-side fetches `GET sentinel /api/v1/approvals?status=PENDING` (httpx) and returns the JSON to the page's existing `setInterval` poll — rendered as an approval queue with risk class, confidence, citations, and the runbook's `risk_class` hint (D8). Approve/Reject/**Acknowledge** buttons per item, POSTing `ExecuteRequest` (approve/reject) or `AcknowledgeRequest` (acknowledge — review round F3: records that the operator handled the incident manually, on Sentinel's approval row only; the incident is left untouched, same posture as reject) server-side through proxy views (the approve POST was already server-side httpx in v1; the proxy keeps the whole dashboard same-origin — a direct browser fetch to :8001 is cross-origin, and widening Sentinel's CORS to satisfy it would reopen exactly the hole M1 narrows). The proxy renders Sentinel's mapped response for the page — success on `EXECUTED`, a plain-text warning otherwise (mapping below) — and **never writes incident status itself**: the graph's `execute_remediation` node writes `EXECUTED` through the guarded status route, the single writer (D9's no-two-writers philosophy applied across services), which is also what makes AUTO-mode executions visible in the tracker without any dashboard click.
- **incident status route — new, small, the only status-write path in v2:** `POST api/v1/incidents/<int:incident_id>/status`, body `{"status": "EXECUTED"}` (the node's only legal write). Guarded: `NEW → EXECUTED` and `APPROVED → EXECUTED` succeed (200); already `EXECUTED` → 200 (idempotent — the node may re-call on an `ALREADY_SUCCEEDED` operation); `DUPLICATE_IGNORED` or unknown id → 409/404 with the current status. The node treats any non-200 as a warning log, never a failure: the operation record (D14) is the authority on outcome, and a failed tracker display write must not fail a real execution. Sentinel's approve-response mapping for the dashboard: `EXECUTED` → success state; `REJECTED` → **warning "rejected by {approved_by}" with NO status change** — `Incident.Status` has no REJECTED (the enum is NEW/APPROVED/EXECUTED/DUPLICATE_IGNORED), the decision is recorded on Sentinel's approval row + the operation record (D14), and the incident stays NEW; `EXPIRED` / `ALREADY_DECIDED` / `NOT_FOUND` → warning, no status change; `UNKNOWN` / `IN_PROGRESS` → warning "reconciling / already running", no status change — the operation record, not the incident, tracks the outcome until reconciliation (D14); transport failure → warning "Sentinel unreachable — decision NOT recorded", incident stays NEW (no claim happened, so a retry is safe — v1's keep-APPROVED-for-manual-retry is obsolete because the claim, not the incident status, is the retry unit).
- **reconciliation queue** (D14): a second section on the same dashboard page, fed by `GET sentinel /api/v1/operations?status=UNKNOWN` through a second proxy view (`/dashboard/operations/`), listing each UNKNOWN operation (action, target, attempts, age) with **Reconcile** and **Retry** buttons. Both POST server-side through proxy views (`/dashboard/operations/reconcile/`, `/dashboard/operations/retry/`) to sentinel's operator endpoints; the page refreshes the queue from the response. Retry is only offered when sentinel's record says the operation is retry-eligible (FAILED, or UNKNOWN with a `not_applied` verdict) — the button state mirrors the guard, and a stale click gets sentinel's `409` rendered as a plain-text warning. Same-origin rule and accessibility floor as the approval queue.
- **decision history** (review round F2): a collapsed `<details>` section under the approval queue, fed by `GET sentinel /api/v1/approvals?status=REJECTED,EXPIRED,ACKNOWLEDGED` through a third proxy view (`/dashboard/decisions/`) on the same `setInterval` poll — one row per settled approval (action, target, decided status, who/when, note), newest first. Read-only. APPROVED and AUTO_APPROVED rows are deliberately absent here: their outcome is the operation's, and the execution-history section below is the authoritative place to read what happened after a decision.
- **execution history** (review round F4): a second collapsed `<details>` section, fed by `GET sentinel /api/v1/operations` (no status filter — every operation, AUTO and approved) through a fourth proxy view (`/dashboard/operations/history/`) on the same poll — one row per operation (action, target, mode, status, attempts count, age), newest first, with attempt counts linking to the reconciliation queue only when something needs action (`UNKNOWN`). Read-only: history has no buttons; the only mutating controls on the page remain approve/reject/acknowledge on pending items and reconcile/retry on UNKNOWN operations.
- **incident listing**: existing dashboard/data endpoint reused for the RAG corpus fetch (pagination added only if the endpoint caps results below ~500).
- **ingest endpoint — unchanged, but now named as the contract**: sentinel's best-effort ingest at the end of `diagnose_rca` POSTs `{OPENWINDOW_URL}/api/v1/incidents` — the **mounted** Django route (`incidents/urls.py` → `views.ingest_incident`): required `root_cause`, `confidence` (0.0–1.0), `target_resource`; optional `citations`, `dry_run_payload`, `raw_log`, `roi`; 10-minute idempotency guard on `(root_cause, target_resource)`; `201` with `{id, status: NEW | DUPLICATE_IGNORED, duplicate}`; ROI write-back lands on `api/v1/incidents/{id}/roi`. Sentinel targets this view **only** — the unmounted ninja `api.py` duplicate (same-looking routes, divergent validation, the v1 divergence disease) is deleted in D11; nothing in v2 mounts it, and any code that targets a ninja router path gets a 404.
- Everything else in openwindow is untouched (plus the D11 deletion pass) — with exactly two v2 additions named above: the proxy views (approval queue + reconciliation queue) and the guarded `POST api/v1/incidents/{id}/status` route; plus the one retirement: the v1 approve view and its dashboard button, in the flip commit.

### CLI — `python -m aiops_sentinel`

| Command | Args | Behavior |
|---|---|---|
| `analyze` | `--file event.json` | Runs the graph on a real event file (replaces v1's hardcoded-sample `main.py`); prints terminal state + thread_id |
| `approvals` | `--status PENDING` | Lists approval rows |
| `acknowledge` | `--thread incident-... --by NAME [--note ...]` | Same as `POST /api/v1/approvals/{thread_id}/acknowledge`; prints the lifecycle outcome (F3) |
| `reconcile` | `--operation op-...` | Same as `POST /api/v1/operations/{id}/reconcile`; prints verdict + updated operation status (D14) |
| `retry` | `--operation op-...` | Same as `POST /api/v1/operations/{id}/retry`; prints updated operation + attempt record (D14) |
| `reindex` | — | Same as `POST /api/v1/rag/reindex` |
| `preflight` | — | Runs D1 model check + settings validation + mount health; exit 0/1 |

Exit codes: 0 success, 1 preflight/settings failure, 2 runtime failure. All output is line-oriented (pipe-friendly; v1's `rich`-free stance kept — the dep is dropped in D11).

---

## Accessibility

The approval queue is the one place a human gates a mutating action, so it gets the accessibility floor a demo dashboard normally skips:

- **Keyboard-operable approve/reject:** Approve and Reject are real `<button>`s in tab order with visible focus; Approve opens a confirm step whose note field is a labeled `<textarea>`. No drag, hover-only, or pointer-gesture interaction anywhere in the decision path.
- **`aria-live="polite"` on the approval queue:** the poll-updated list announces added/removed items without stealing focus; the live region wraps the list container, so a screen reader gets one coherent announcement per change instead of a re-read on every poll tick.
- **Risk class is never color-only:** badges carry text (`low`/`high` plus the runbook hint), not just a red/green dot; confidence renders as a number beside its bar — the bar is decoration, the number is the fact.
- **Expiry is text, not an animation:** `expires_at` renders as an absolute time string ("expires 14:32 UTC"); any countdown is visual enhancement whose absence conveys nothing.
- **Poll failure is visible, not silent:** if the proxy poll errors, the queue shows a plain-text "approvals unavailable — retry" line rather than an empty list — an empty queue and a broken poll must never look the same.

---

## Implementation Detail

### Settings (adopting person-api's `BaseSettings` pattern — fixes v1's config inconsistency)

```python
# aiops_sentinel/config.py
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SENTINEL_", env_file=".env", extra="ignore")

    QWEN_MODEL: str = "Qwen4-35B-A3B-oQ4e-mtp"      # D1 — the only default in the repo
    QWEN_BASE_URL: str = "http://127.0.0.1:8000/v1"
    QWEN_API_KEY: str = Field(default="1234",
        description="local omlx dummy key — never a real credential; real "
                    "deployments source SENTINEL_QWEN_API_KEY from env")
    HOST: str = "127.0.0.1"                          # M1 — explicit loopback
    PORT: int = 8001
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_REPAIR_RETRIES: int = 1                      # D7
    CONFIDENCE_AUTO_THRESHOLD: float = 0.6           # D8 (certify uses 1.1)
    APPROVAL_TTL_MINUTES: int = 30                   # D4
    TOOL_TIMEOUT_SECONDS: float = 10.0               # D14 — per-attempt side-effect
                                                     #   budget; timeout -> UNKNOWN,
                                                     #   never a blind retry
    EXECUTION_RETENTION_DAYS: int = 30               # D9
    THREAD_RETENTION_DAYS: int = 7                   # D4
    RAG_TOP_K: int = 5                               # D5
    CORRELATION_WINDOW_SECONDS: int = 10             # v1 Correlator concept, now real
    STATE_DB_PATH: Path = "state/sentinel.sqlite"    # D4/D9 — one file
    OPENWINDOW_URL: str = "http://127.0.0.1:8003"
    PERSON_API_URL: str = "http://127.0.0.1:8002"
```

### Lifespan wiring (order matters)

```python
# aiops_sentinel/api.py — pseudocode
async def lifespan(app):
    settings = get_settings()
    await check_model_served(settings)          # D1 — fail fast BEFORE serving
    db = await open_store(settings.STATE_DB_PATH)   # WAL; create tables if absent
    # Saver construction (probe-verified against the SDK's own from_conn_string
    # body): it takes NO serde argument and never calls setup() — so strict
    # msgpack (D4 rule 5) means constructing manually, and setup() is ours to
    # run (langgraph#8549: adelete_thread never self-setups, so setup must
    # precede any prune). There is no close()/aclose() — exiting the
    # connection's context IS the shutdown.
    async with aiosqlite.connect(str(settings.STATE_DB_PATH)) as conn:
        saver = AsyncSqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None))
        await saver.setup()                     # SDK checkpoint tables FIRST
        await prune_retention(db, saver, settings)  # D9/D4 — prunes old threads via
                                            #   saver.adelete_thread (the sync
                                            #   delete_thread raises on the event loop)
        await sweep_orphan_executing(db)      # D14 — operations left EXECUTING at boot
                                            #   -> UNKNOWN (crash mid-side-effect);
                                            #   resolved via reconciliation, never retried
        await build_rag_index(db, settings)   # D5 — best-effort per source
        graph = compile_graph(db, QwenStructuredLLM(settings), retriever,
                              mcp_client, saver)
        async with mcp_server.session_manager.run():   # D6 — required for Mount;
                                            #   safe here: streamable_http_app()
                                            #   ran at import (see D6)
            yield
```

### Node bodies (contracts; implementer fills logic — shapes are fixed by D3–D10)

```python
async def correlate_and_retrieve(state):
    # 1. fetch recent incidents from openwindow (list_recent_incidents tool,
    #    in-process client; on RequestError -> empty history + degraded log)
    # 2. group by fingerprint within CORRELATION_WINDOW_SECONDS; compute
    #    Correlation (REAL distinct counters — M9 fix)
    # 3. query = error_signature + service + endpoint + symptom terms
    #    retriever.search(query, k=RAG_TOP_K) -> retrieved_chunks
    return {"correlation": ..., "retrieved_chunks": ...}

async def diagnose_rca(state):
    prompt = build_prompt(state.incident, state.correlation, state.retrieved_chunks)
    #   prompt includes chunk_ids + section headers so citations are nameable
    try:
        out = await llm.complete_structured(LLMRCAOutput, messages=prompt)  # D7 wrapper
    except LLMUnavailable as exc:
        rca = RCAResult(root_cause="llm_unavailable", confidence=0.0,
                        dry_run_action="manual_review", fallback=True,
                        fallback_reason=exc.reason,
                        evidence_citations=trace_citations(state))  # server-side trace refs
    else:
        #   server attaches verified=False / fallback=False / fallback_reason=None —
        #   the strict target has no such fields (D7), so a hallucinated degraded
        #   or pre-verified state cannot ride through
        rca = RCAResult.from_llm(out)
    rca.evidence_citations = validate_citations(rca.evidence_citations, db)  # D5
    #   unverified chunk citations: dropped + confidence halved (logged);
    #   if ALL runbook citations failed -> dry_run_action forced manual_review
    dry_run = None
    degraded = False
    if rca.dry_run_action != "manual_review":
        #   build_dry_run runs HERE (prepare/low — pure payload construction), not
        #   at execute time: policy_gate freezes this payload into
        #   operations.dry_run_json (NOT NULL) and ApprovalInterruptPayload.dry_run
        #   (required) — an operation must never exist without its frozen payload
        #   (D14), and the gate is pure-until-interrupt, so the payload has to be
        #   in state before the gate runs.
        dr = await client.call_tool("build_dry_run",
                {"action": rca.dry_run_action, "target": state.incident.service})
        if dr.is_error:
            #   same mutation pattern as all-citations-failed: no payload -> no
            #   operation -> MANUAL_REVIEW; visible via degraded + warning log
            rca.dry_run_action = "manual_review"
            degraded = True
        else:
            dry_run = DryRunPayload.model_validate(dr.structured_content)
    # best-effort incident ingest — v1 behavior kept (its D11 deletion pass removed
    # the sentinel-side reporter, not this loop step): POST {OPENWINDOW_URL}/api/v1/incidents,
    # the MOUNTED Django view (incidents/urls.py -> views.ingest_incident) — never the
    # unmounted ninja duplicate (deleted in D11). Payload: root_cause, confidence,
    # target_resource = state.incident.service, citations, dry_run_payload (when built),
    # raw_log. 201 -> incident_id = str(data["id"]); the view's 10-minute
    # (root_cause, target_resource) idempotency guard answers DUPLICATE_IGNORED with the
    # existing id — handled identically. Any failure (transport, non-201) logs a warning
    # and leaves incident_id None: the analysis never fails because the tracker is down,
    # and /health + the response's null incident_id keep the gap visible.
    incident_id = await ingest_incident_best_effort(state, rca, dry_run)
    return {"rca": rca, "dry_run": dry_run, "incident_id": incident_id,
            "degraded": state.degraded or rca.fallback or degraded}

async def policy_gate(state):
    decision = decide_policy(state.rca)                     # D8 — pure
    if decision.mode == "MANUAL_REVIEW":
        return {"policy": decision}                  # no operation: nothing was decided
    op = insert_operation_if_absent(state)                # D14 — UNIQUE(thread_id),
    #   ON CONFLICT DO NOTHING: gate re-execution never duplicates or mutates it.
    #   FREEZE: dry_run_json = state.dry_run (built at diagnose_rca) — non-null by
    #   construction here: any non-manual_review action reached state.dry_run or was
    #   mutated to manual_review upstream, and MANUAL_REVIEW never creates an operation
    if decision.mode == "AUTO":
        insert_approval_if_absent(state.thread_id, status="AUTO_APPROVED",
                                  approved_by="policy")
        return {"policy": decision, "operation_id": op.operation_id}
    # APPROVAL_REQUIRED:
    insert_approval_if_absent(state.thread_id, status="PENDING", expires_at=now+TTL)
    payload = ApprovalInterruptPayload(...from state, operation_id=op.operation_id...,
                                        dry_run=state.dry_run)   # frozen copy, same value
    resume_value = interrupt(payload.model_dump(),               # PAUSES HERE
                             response_schema=ApprovalDecision)   # pre-commit
    #   validation (D2): a malformed resume leaves the interrupt pending and
    #   retryable — the value arriving here is schema-valid by construction
    decision_in = ApprovalDecision.model_validate(resume_value)   # typed cast
    # CLAIM PROTOCOL (D9): /api/v1/execute already recorded the decision — a single
    # conditional UPDATE (PENDING -> APPROVED/REJECTED WHERE expires_at > now) — and
    # resumes only when the claim landed. The gate NEVER writes the decision; it
    # verifies the claim, so no transition has two writers (a second dashboard click
    # or a replayed POST races nothing here):
    row = get_approval(state.thread_id)
    if row is None or row.status not in ("APPROVED", "REJECTED"):
        # Defensive: no claim landed (stale/forged Command, or the row was settled
        # between claim and resume). Nothing is decided here — expire the operation
        # and terminate through finalize; no handler invocation ever runs.
        mark_operation(op, "EXPIRED")                    # guarded transition (D14)
        return {"policy": decision, "approval": None}      # routes to finalize
    approved = row.status == "APPROVED"          # the claimed row decides, not the resume value
    if not approved:
        mark_operation(op, "REJECTED")                    # guarded transition (D14)
    return {"policy": decision, "approval": decision_in}

# workflow.py conditional edge after policy_gate:
#   state.approval is None and policy.mode == "AUTO"        -> execute_remediation
#   state.approval and state.approval.approved              -> execute_remediation
#   otherwise                                               -> finalize
```

```python
async def execute_remediation(state):
    # via in-process MCP client (single invocation path — D6). The dry-run payload
    # is state.dry_run — built at diagnose_rca, frozen by policy_gate into the
    # operation row. NEVER rebuilt here: the executed action must match the
    # approved payload exactly, and the tool reads the frozen copy from
    # operations.dry_run_json server-side (it never accepts a caller-supplied one).
    res = await client.call_tool("execute_remediation",
            {"action": state.rca.dry_run_action, "target": state.incident.service,
             "approval_id": state.thread_id})
    #   the tool does, in order (D14): re-validate the approval row (D4 rule 4);
    #   consult the operation record — SUCCEEDED -> ALREADY_SUCCEEDED with the
    #   recorded result, live EXECUTING -> ToolError conflict; else write EXECUTING
    #   (write-ahead, before the side effect), open an attempt row (attempt_no =
    #   max+1), run the handler under TOOL_TIMEOUT_SECONDS: timeout -> attempt +
    #   operation UNKNOWN; definitive pre-effect error -> FAILED; success -> SUCCEEDED
    if res.is_error:
        # ToolError conflict (live EXECUTING), server-side approval rejection, or
        # handler failure surfaced as is_error. structured_content is None on
        # error results (probe-verified) — NEVER model_validate it. Map to a
        # lifecycle outcome and route to finalize; never raise through the graph
        # (D7's never-5xx extends to the tool surface):
        return record_tool_failure(res)     # degraded=True; detail from res.content
    result = ExecuteToolResult.model_validate(res.structured_content)  # Pydantic
    #   return annotation — a bare dict would yield structured_content=None
    #   even on success (Interfaces, tool contracts)
    record = ExecutionRecord.model_validate(result.attempt)   # attempt row
    if state.incident_id is not None and result.status in ("EXECUTED", "ALREADY_SUCCEEDED"):
        #   operation success -> incident EXECUTED — the ONLY incident-status write in
        #   the graph (single writer, D9's philosophy across services) via openwindow's
        #   guarded route: POST api/v1/incidents/{id}/status {"status": "EXECUTED"}
        #   (NEW|APPROVED -> EXECUTED; idempotent 200 on EXECUTED; 409/404 otherwise).
        #   FAILED/UNKNOWN write NOTHING to the incident: Incident.Status has no such
        #   values (NEW/APPROVED/EXECUTED/DUPLICATE_IGNORED) — the operation record
        #   tracks the outcome (D14) and the dashboard's reconciliation queue surfaces
        #   it. Non-200 / transport failure -> warning log, never a graph failure: a
        #   tracker display write must not fail a real execution. incident_id None
        #   (ingest failed) -> skip; there is no incident to update.
        await openwindow_incident_executed(state.incident_id)   # status-checked, no retry
    return {"execution": record,
            "operation_id": result.operation_id}

async def finalize(state):
    roi = compute_roi(state)                                 # D10 — real counters,
    if state.incident_id is None:
        roi.writeback_status = "not_attempted"   # ingest failed -> no incident to key on
    else:
        # keyed by incident id — POST /api/v1/incidents/{id}/roi (D10: status-checked,
        # one retry; v1 keyed by fingerprint nowhere — the mounted route takes the id)
        ok = await openwindow_roi(state.incident_id, roi)    # checked + 1 retry
        roi.writeback_status = "ok" if ok else "failed"
    return {"roi": roi}
```

### LLM prompt assembly (determinism-preserving)

System prompt states the schema contract, the whitelist, and the citation rule ("cite chunk ids from the provided context only; never invent ids"). User message embeds: incident JSON, correlation summary, retrieved chunks as `[{chunk_id, doc_id, section, body_excerpt}]`. Temperature 0 (D7). The prompt never embeds raw log beyond `raw_log`'s 8KB cap. No model name appears in the prompt (D1).

---

## Migrations

Ordering keeps `run_all_tests.py` green at every step (v1 suite runs throughout; new suites land with the code they cover):

1. **Root deps + deletion pass (D11):** drop 7 unused deps; `uv lock`; delete openwindow dead code + sentinel gen-1 (`app/`, `engine/`, sample CLI) in one commit each; run v1 suite → green (sentinel tests deleted with the code; openwindow tests for deleted modules removed).
2. **person-api cross-cutting fixes (D11):** engine-wide `statement_timeout` (H3), `/test/*` gating (M3), loopback bind + CORS narrowing (M1); v1 suite + chaos db-timeout scenario still green (chaos injects via the test route, which keeps working under the gate when `TESTING=1` — chaos's pytest env sets it).
3. **Sentinel skeleton (D1, D11):** add the `sentinel-v2` dependency group (D2 pins) to root pyproject **and `uv lock` — before anything imports them**; confirm the resolved fastapi/starlette/pydantic satisfy `mcp==2.3.0`'s constraints (`starlette>=0.27`, `pydantic>=2.12`) and re-run the SDK compat check **against the locked versions** (the compat research ran against newer FastAPI/Starlette than the lock holds — D2's lockfile caveat); then: new package `aiops_sentinel/`, Settings, `complete_structured` + preflight (D7/D1), store/db.py + WAL, `/health`, CLI `preflight`. No graph yet — `/api/v1/analyze` still served by a thin v1-behavior shim importing nothing from old `app/` (kept only until step 5; deleted after).
4. **Tools + MCP (D6):** registry, handlers (whitelist inside `execute_remediation`), mcp_adapter, mount + lifespan wiring; `test_tools_mcp` (in-process Client + one HTTP-mount test).
5. **Graph + RAG + HITL (D2–D5, D8–D10, D14):** state schemas, five nodes, workflow compile with `AsyncSqliteSaver`, FTS5 index build + citation validation, policy, approvals/operations/attempts tables (D14), ROI v2; delete the step-3 shim; retire openwindow's v1 approve view + incident-list Approve button, land the dashboard approvals queue (sole decision surface) with its acknowledge action, the reconciliation queue, the decision-history and execution-history sections, and the guarded incident-status route; `test_graph`, `test_hitl`, `test_rag`, `test_policy`, `test_operations`, `test_api_contract`. **Flip-and-abandon (review round F5):** incidents the *v1* pipeline left in APPROVED but never executed are **abandoned at the flip** — v1's approve view and its in-memory state are gone in the same commit, and those incidents have no durable record v2 can resume from. They stay wherever v1 left them in person-api (APPROVED, un-executed); re-analyzing the fault creates a fresh v2 thread and operation. This is accepted, not migrated: the window is one deploy, and a half-executed v1 approval has no operation record to reconcile against.
6. **Harnesses + certification (D12):** `integration/conftest.py` drops its model pin (imports Settings default — D1), gains graph-level e2e (chaos → analyze → approvals via HTTP → execution evidence); `certify.py` preflight additions + HITL/CITATION/MCP-contract proof sections + model-id in evidence; `run_all_tests.py` suite list updated; chaos wording fix.
7. **Docs + corpus (Documentation Plan, D5):** READMEs, runbook corpus extension — including **`symptom_keywords` seeded for every runbook and the corpus signature lint added to `test_rag`/certify** (D5's coverage precondition; lint and seeding land in the same step so the suite stays green at every earlier step — only `db_latency.md` carries literal signature tokens today), `docs/dev/architecture.md` created (repo has none today), v1 stale docs deleted.

Compatibility notes: `/api/v1/analyze`'s **request** stays wire-compatible for person-api throughout — that is the contract that matters, because the reporter posts it and reads only the status code back (verified: `error_reporter.py` logs `analyze_status`, never parses the body). The analyze **response envelope** changes (`ingested`/`duplicate`/nested `rca` replaced by the flat `AnalyzeResponse`, `incident_id` kept — Data Structures); no in-repo consumer reads the body, so nothing breaks, and the claim is stated precisely rather than aspirationally. `/api/v1/execute` is the one breaking request contract — step 5 flips sentinel and openwindow together (same commit). `/api/v1/executions` stays additive-only forever (certify + any v1-era scripts).

Rollback: every step lands as small commits (step 1 is explicitly one commit per deletion), so `git revert` is the rollback story and no step is a one-way door. Two specifics: a step-1 revert must re-run `uv lock` — the lockfile is committed, so the revert restores the old dependency tree but the environment needs the re-lock; step 5's schema additions are `CREATE TABLE IF NOT EXISTS` only, so reverting leaves orphan tables the old code never reads — harmless. The step-3 shim deleted at the end of step 5 is recoverable from git history if step 6 shows it was still load-bearing.

---

## Testing Philosophy

### Graph routing and state

Each test builds its own graph with a fresh `AsyncSqliteSaver` on a tmp SQLite file — the documented LangGraph pattern that prevents state leaking between tests — and a stub `StructuredLLM` injected through the graph factory (constructor argument, never `mock.patch`). Tests drive `ainvoke` with a thread config and assert on the terminal state: every policy branch (AUTO executes inline, APPROVAL_REQUIRED interrupts with a well-formed payload, MANUAL_REVIEW terminates), every resume path (claimed+approved → EXECUTED, claimed+rejected → REJECTED, resume with no claimed decision → defensive EXPIRED — the gate verifies claims, it never writes them, D9), and the degraded path (stub raises `LLMUnavailable` → fallback RCA, HTTP 200, `degraded: true`). Routing assertions come from the final state shape, not from log scraping.

### Gate purity and interrupt replay

LangGraph re-executes an interrupted node from the top on resume, so the gate's pre-interrupt behavior must be idempotent. A dedicated test invokes `policy_gate`'s body twice with identical state and asserts the approval row count is unchanged and the payload is identical. A second test forces a real resume after a simulated "crash" (re-invoke with the same thread_id without closing the saver) and asserts no duplicate execution rows appear. These two tests are the regression guard for the documented footgun; if a future change adds a side effect before `interrupt()`, they fail.

### Restart-resume durability

The headline HITL proof: invoke an incident that lands in APPROVAL_REQUIRED, exit the saver's connection context (there is no `close()` — exiting the connection's context is the lifecycle, D4), open a *new* graph instance against the same file, resume with an approved `Command`, and assert the execution record exists with `mode="approved"`. This is the test that justifies SQLite-over-InMemorySaver, and certify's HITL PROOF section is its live, zero-stub equivalent. Two configuration-level assertions ride along in the same suite: the compiled graph's invocation carries `DURABILITY` (the module constant — LangGraph accepts typos silently, so the constant and its assertion are the only guard, D4), and the strict msgpack serde is proven behaviorally — a checkpoint blob carrying a disallowed type is refused on load by the injected strict saver (D4 rule 5; no test asserts on `LANGGRAPH_STRICT_MSGPACK` — the env var is import-frozen, langgraph#7847).

### Operation record durability (D14)

Four tests own the crash-window story. (1) **Crash mid-side-effect:** a stub handler that raises after the write-ahead `EXECUTING` write but before settling; reopen the store, run the startup sweep, assert the operation is `UNKNOWN` with its attempt row intact. (2) **Timeout → reconcile → retry:** a stub handler that sleeps past `TOOL_TIMEOUT_SECONDS`; assert attempt and operation `UNKNOWN` and no automatic retry; then a stub `reconcile` proving non-application, retry, and assert `attempt_no=2` under the **same** `operation_id`, ending `SUCCEEDED`. (3) **Reconcile proves applied:** `UNKNOWN` → `SUCCEEDED` with no second attempt — the recovery that must *not* re-run the handler. (4) **Idempotent short-circuit:** re-invoke execute on a `SUCCEEDED` operation; assert the recorded result comes back and the attempt count is unchanged — the double-clicked-approve case. The existing gate-purity double-invoke test gains one assertion: the operation row count is unchanged too (insert-if-absent on `thread_id`).

### Tools over the real protocol

Every tool is exercised through the SDK's in-process `Client(mcp_server, raise_exceptions=True)` — real schema validation, real structured content, real `is_error` semantics. Negative paths matter more than happy paths here: non-whitelisted action must yield `ToolError` surfaced as `is_error=True`; `execute_remediation` with a missing, expired, or action-mismatched `approval_id` must fail *server-side* (the test passes a valid-looking graph state with a bad approval row, proving the graph's memory is not trusted). The regression guard for the design's own conflict path: a tool raising `ToolError` mid-execute (live `EXECUTING` conflict, or any server-side rejection) must make the **node return a lifecycle outcome, the graph complete, and the endpoint answer 200** — `structured_content` is `None` on error results, so any code path that validates it without checking `is_error` first fails this test. One read-only tool also runs over the HTTP mount — a real uvicorn on an ephemeral localhost port — because the mount, the session-manager lifespan, and the 421 localhost default are the product under test for external hosts.

### RAG and citations

Real FTS5 on temp databases: chunk-id stability across rebuilds (same content → same ids), bm25 ranking sanity (exact signature query ranks the right runbook first), index refresh on content-hash change, and the citation validator's both-halves: a real quote from a real chunk verifies; a hallucinated chunk id or a near-miss quote does not. The confidence-halving rule gets a validator test (drop + halve, logged); the all-citations-failed downgrade gets a **graph test** instead — a stubbed LLM whose only citations are hallucinated chunk ids drives the run to terminal `MANUAL_REVIEW` with `dry_run_action` forced to `manual_review` (D8 row 4 is enforced in `diagnose_rca`, so the gate's policy unit test cannot observe the condition — testing it there would test a row that never matches). Two more own the quiet failure modes: the **corpus signature lint** (every runbook's chunk set contains its canonical `error_signature` token(s) or ≥3 `symptom_keywords` — D5's coverage precondition, since substring ≠ FTS5 token match and a miss is invisible until citations go missing), and the **zero-citation policy case** (`RCAResult(confidence=0.9, evidence_citations=[])` → `MANUAL_REVIEW` via D8's fail-safe default row — a degenerate response must never `AUTO`-execute).

### API contracts

ASGITransport against the real app with a stub LLM. The analyze request schema is asserted byte-compatible with person-api's error-reporter payload (a fixture shared conceptually with the v1 reporter test). The executions endpoint gets an additive-only compatibility assertion: the v1 field set is present and unchanged, new fields are extra (the `ExecutionRead` additive set — D14); the new `GET /api/v1/operations` shape (operation + attempts) is asserted alongside it. `/api/v1/execute` lifecycle outcomes (EXECUTED / REJECTED / EXPIRED / ALREADY_DECIDED / NOT_FOUND / IN_PROGRESS) are asserted for valid requests — all 200 with status field — and 422 only for malformed bodies. The acknowledge endpoint's outcomes (ACKNOWLEDGED / NOT_FOUND / ALREADY_DECIDED / EXPIRED — same 200-until-malformed posture) are asserted alongside, including the negative: acknowledge never resumes the graph and never writes incident status. Never-5xx is asserted structurally: the stub LLM is configured to raise every exception class the wrapper catches (including the empty-choices IndexError case that broke v1), and each must produce a 200 fallback response.

### Integration and certification (zero-mock, scoped)

The integration suite keeps v1's by-construction honesty: real subprocesses, real HTTP, real PostgreSQL, real LLM, real chaos injection, real checkpointer files. v2 additions: a graph-level e2e (inject fault → analyze → pending approval visible via `/api/v1/approvals` → approve via openwindow's approval queue → execution evidence from `/api/v1/executions` → the incident shows EXECUTED, written by the graph through the guarded status route), and citation validation asserted against live RCA output. `certify.py` runs with `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` for its HITL proof — a config knob, not a mock — and records the model id and threshold in the evidence block so every verdict is attributable. The scoped no-mock claim is written into the README the same way (integration + certify + real-receiver tests are mock-free; unit tests inject protocol doubles).

---

## Documentation Plan

### `services/aiops-sentinel/README.md`

**Audience:** operators and prospective readers of the reference.

Rewritten for v2: the graph topology diagram (the D3 mermaid, rendered), the four pillars mapped to code, the model single-source-of-truth explanation (D1) including the one-model-at-a-time workflow and the swap procedure, the scoped zero-mock claim stated precisely, the policy decision table, and the approvals workflow from dashboard to execution. The v1 README's stale test counts and the unscoped no-mock claim are deleted, not corrected — the counts live in CI output now.

### `docs/dev/architecture.md` (new — repo has none today)

**Audience:** developers.

The repo-level v2 topology: three services + LLM server + stores, the corrected data-flow diagram (the plan's §2 arrow inversion fixed: openwindow → sentinel execute, sentinel → openwindow status/ROI), the package-name convention (`aiops_sentinel/`, no `app/`), the one-SQLite-file store layout, and the dependency pins policy (langgraph trio lockstep with the ≥3.1.2 checkpoint-sqlite floor and its advisory; `mcp==2.3.0` exact; model id nowhere but `config.py`) plus the two runtime posture settings that are easy to lose in a refactor: `DURABILITY` as a module constant (D4) and the strict msgpack serde injected at the saver constructor (D4 rule 5 — not the env var; that one is import-frozen, langgraph#7847). This file becomes the source of truth the v1 openwindow `docs/architecture.md` pretended to be before it was deleted (D11).

### `apps/openwindow/README.md` and dashboard docs

**Audience:** operators.

The approvals queue section: where pending approvals come from (sentinel `/api/v1/approvals`), what the approver sees (risk class, confidence, citations, runbook risk hint), the approve/reject/expire lifecycle including TTL behavior, and the new execute request/response contract. The stale `docs/architecture.md` reference is removed.

### Runbook corpus (`aiops_sentinel/rag/runbooks/`)

**Audience:** the LLM (via retrieval) and operators.

Existing four runbooks migrated with extended frontmatter (`risk_class`, `symptom_keywords`) and one new runbook per chaos scenario family not already covered. Each runbook's `manual_triage_base_minutes` is reviewed against v2's measured approval-wait + agent time so ROI stays plausible rather than aspirational.

### `scripts/` and harness docs

**Audience:** operators running certify.

`launch_sentinel_ops.sh` loses its model pin (D1) and gains the preflight gate description; certify docs gain the new proof sections, the `--model` flag, the threshold-1.1 HITL configuration, and the evidence-block model attribution. The chaos README's scenario count (7, not 6) and the `pythonpath` import-hack caveat are corrected in the same pass.

---

## Risks / Trade-offs

### LangGraph dependency tax

**Risk:** ~55 transitive packages (58 total measured with exactly the three pins — the earlier "~41" estimate was ~35% low) including langsmith (hard dep) pulling a second HTTP stack (`httpx2`) alongside the repo's carefully pinned `httpx` — confirmed co-resident in the probe tree — plus ormsgpack and sqlite-vec riding in as hard deps (D5); minor-version bumps could reintroduce churn despite the semver policy.

**Mitigation:** lockstep pinning rule documented in `docs/dev/architecture.md` (bump langgraph first, re-lock the trio, run the graph suite — never bump one alone); langsmith tracing stays off (no API key anywhere); uv.lock freezes the tree; outbound service calls remain on `httpx` (separate distribution, no pin conflict). The tax is re-evaluated if langgraph's issue tracker shows core-execution bugs (current bug clusters are in stores/checkpointers, per research).

### Interrupt replay side effects

**Risk:** the documented LangGraph behavior — resume re-executes the interrupted node from the top — could silently duplicate side effects if future changes add I/O before `interrupt()`.

**Mitigation:** the gate-purity rule (D4) with two dedicated tests (double-invoke idempotence, crash-resume no-duplicates); the only permitted pre-interrupt effect is the insert-if-absent approval write (`ON CONFLICT DO NOTHING` — never `DO UPDATE`, which would reset the TTL and resurrect decided rows); code review checklist item in the architecture doc.

**Schema-change edge (same family):** if `ApprovalDecision` evolves across a deploy while PENDING interrupts exist, resume validation uses the schema persisted in the interrupt, but the node's `model_validate` runs against the new class — a resume valid under the old schema can fail the new one. Rule: `ApprovalDecision` changes are additive-optional within a release line; a breaking change ships with a startup sweep that expires PENDING approvals (and their threads) so no old-schema interrupt survives a deploy.

### Split-brain: checkpoint vs. operation record (D14)

**Risk:** two durable stores describe the same action and can disagree — the checkpoint says "pending" while the operation says `SUCCEEDED`, or a crash between the two writes leaves one ahead of the other.

**Mitigation:** the disagreement is by design, not a bug: each store owns one question (workflow position vs. business outcome — D14's table), and the execute path's rule is fixed — **the operation record wins for business outcome**; the checkpoint is never read to decide "did the action run?". The write-ahead order (`EXECUTING` before the side effect) makes the ambiguous window small and always `UNKNOWN`-typed, never silently pending. A disagreeing pair is detectable (operation `EXECUTING` + checkpoint past the gate = crash window) and the startup sweep converts it into a reconcilable state. Residual risk: `UNKNOWN` operations pile up when targets expose no queryable state — the dashboard surfaces them (`/health`'s `operations_unknown`), and the trigger to build real reconcile probes is the first time an operator has to resolve one by hand.

### Model contention with the dev agent

**Risk:** the coding agent (this session's model) runs on the same omlx server as the pipeline. Certifying against Qwen3.8 evicts Qwen4 — killing the agent mid-session — and a stale pin degrades or fails every RCA (v1's H1 class).

**Mitigation:** D1 removes every hardcoded model id (nothing to drift); startup preflight converts a wrong pin into a loud boot failure instead of silent fallback; certify records the model id in evidence and warns on model change between runs; README documents the swap procedure and the dedicated-session workflow. Residual risk: an operator swapping models while sentinel runs — the next call fails into the D7 fallback (degraded 200s, not 5xx) until restart; acceptable, documented.

### SQLite single-writer and checkpoint growth

**Risk:** all sentinel state (checkpoints, RAG index, approvals, executions) lives in one SQLite file; concurrent writers (graph runs + dashboard polls + reindex) could serialize or lock; checkpoint history per thread grows unboundedly (research-flagged).

**Mitigation:** WAL mode (readers don't block the writer); localhost incident volume makes write serialization a non-issue (writes are per-incident, sub-millisecond); retention prunes (D4/D9) bound both tables and checkpoint threads at startup; the single file is also the single backup story — one `cp` before a demo. If volume ever demands it, the stores module is the only file that changes (saver connection string is config).

### Lexical retrieval recall

**Risk:** BM25 misses paraphrased queries (an incident describing "workers timing out" against a runbook titled "Database Latency"), silently lowering RCA citation quality.

**Mitigation:** symptom_keywords frontmatter widens the lexical surface; certify's CITATION PROOF section watches live citation quality; the `Embedder`/`Retriever` protocols plus the documented trigger (corpus >~200 chunks or eval-measured recall failure) define the upgrade path without building it now. An embedding model would also have to share the one-model-at-a-time budget (D1) — a real constraint the trigger accounts for.

### MCP SDK velocity

**Risk:** the official SDK moved 2.0→2.3 in nine weeks with five deprecated features; a future minor could break the mount or the in-process client API.

**Mitigation:** exact pin `mcp==2.3.0` + `mcp-types==2.3.0`; the adapter isolates the SDK surface to one file (`mcp_adapter.py`) — the registry and handlers are SDK-free, so an SDK migration touches one module; quarterly `pip index versions mcp` check folded into the docs-dev maintenance notes.

### Breaking `/api/v1/execute` contract

**Risk:** v2 changes the execute request shape; any v1-era script or dashboard build calling the old contract fails at the cutover.

**Mitigation:** the only known consumer is openwindow's approval queue (the v1 approve view is retired in the same flip), flipped in the same commit (Migration step 5); the response carries explicit lifecycle statuses so a stale caller fails loudly (`NOT_FOUND`/`ALREADY_DECIDED`) rather than double-executing; `/api/v1/executions` stays additive-only and `/api/v1/analyze`'s request stays wire-compatible (its response envelope changes, but the reporter reads only the status code — Migrations' compatibility notes), so the blast radius is one endpoint with one in-repo consumer.

### ROI plausibility

**Risk:** v2's measured ROI (agent seconds + approval wait vs. a frontmatter-estimated manual baseline) could produce embarrassing or absurd "time saved" numbers in a showcase — the baseline is an opinion, not a measurement.

**Mitigation:** the baseline stays frontmatter-declared and visible in the response (`manual_base_minutes` next to `time_saved_minutes`), so the estimate is honest about its source; runbook frontmatter is reviewed against measured values (Documentation Plan); approve-wait attribution (D10) makes the number *more* defensible than v1's, not less.

---

## Appendix: plan-to-design traceability

| Plan element | Design decision |
|---|---|
| §1 objective, contracts preserved | Context; D11 (contracts), Goals |
| §2 high-level diagram (inverted execute arrow) | D3 (corrected topology) |
| §3A Runbook RAG, citation requirement | D5 (FTS5 + verified citations), D12 (CITATION PROOF) |
| §3B four LangGraph nodes | D2, D3 (+ finalize node), D8 |
| §3C MCP decoupled capabilities | D6 (registry + adapter + single path) |
| §4 proposed layout (`src/`) | D11 (flat package adaptation) |
| §5.1 Milestone 1 | Migration steps 3–5 |
| §5.2 Milestone 2 | Migration steps 4–5 |
| §5.3 Milestone 3 certification | D12, Migration step 6 |
| Model pin `Qwen3.8-27B` (stale) | D1 (`QWEN_MODEL` single source, default Qwen4-35B-A3B) |
| User addition 2026-12-04: durable Operation Record — identity across retries/restarts/trace ids; timeout → UNKNOWN → reconcile before retry | D14 (+ D3/D4/D6/D9/D11–D13 edits) |
| Design review round 2026-12-04 (external): `is_error` crash path, D8 zero-citation hole, strict msgpack, lockfile compat step, corpus signature lint, full API schemas | D4 rules 1/5 + DURABILITY, D8 default row, D2 pin rationale + lockfile caveat, D5 corpus lint + sqlite-vec note, Data Structures API schemas (+ corrected AnalyzeRequest example vs. the real reporter payload), Interfaces tool return models, Migrations step 3 |
| User decision round 2026-12-04: review Finding 3 (promote pseudocode to full code) **declined** — design-doc-only stands; `record_execution` removal **confirmed** (no veto); doc promoted to an OpenSpec proposal | Proposal: `openspec/changes/sentinel-ops-v2/` — this file is that proposal's `design.md` |
| User-impact review 2026-12-04 (F1–F5) + personas: F1 pinned (both mutating tools declare reconcile handlers; certify exercises one live), F2 decision-history view, F3 acknowledge action, F4 execution-history view, F5 flip-and-abandon sentence, personas section | D6 (reconcile pinning), D9/D14 (ACKNOWLEDGED terminal state + DDL), Interfaces (acknowledge endpoint, approvals status list, CLI row), dashboard section (three new views + third button), D12 (HITL acknowledge test, RECONCILE PROOF), Migrations step 5 (F5), Goals (operator-visible audit trail); `proposal.md` personas; specs + tasks in lockstep |