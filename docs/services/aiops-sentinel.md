# AI Ops Sentinel Service Guide

AI Ops Sentinel is the analysis engine of the stack: a FastAPI service on `127.0.0.1:8001` that wraps a LangGraph stateful RCA pipeline, exposes its six tools over MCP, and records every decision and outcome in a single SQLite file. It never mutates anything itself — the only side effects are the whitelisted remediation POST it drives through person-api and the incident-status/ingest writes it posts to openwindow.

Source of truth for the stack: [architecture.md](../dev/architecture.md). This doc covers the service's own shape — startup order, HTTP surface, MCP mount, CLI. The internals have their own docs: [RCA pipeline](../concepts/rca-pipeline.md), [policy gate](../concepts/policy-gate.md), [knowledge base](../concepts/knowledge-base.md), [HITL & execution](../concepts/hitl-and-execution.md), [observability](../concepts/observability.md).

## Module map

All paths under `services/aiops-sentinel/aiops_sentinel/`:

| Module | Role |
|---|---|
| `api.py` | FastAPI app, lifespan, every HTTP endpoint, the MCP mount (1,469 lines — the largest module) |
| `config.py` | `Settings` — every knob's design default, `SENTINEL_` env prefix, boot-refusing validators |
| `cli.py` | `python -m aiops_sentinel` — seven subcommands sharing logic with the HTTP cores |
| `graph/` | State, nodes, workflow compilation (see [rca-pipeline.md](../concepts/rca-pipeline.md)) |
| `llm/` | `QwenStructuredLLM` wrapper + startup `preflight` |
| `tools/` | Registry, models, handlers, MCP adapter (see below) |
| `rag/` | FTS5 index build + retriever (see [knowledge-base.md](../concepts/knowledge-base.md)) |
| `store/` | SQLite DDL + the three ledgers: approvals, operations, attempts |
| `approval_sweep.py` | Expired-row settlement + parked-thread recovery (see [hitl-and-execution.md](../concepts/hitl-and-execution.md)) |
| `roi.py` | ROI computation at finalize |

## Lifespan order

The startup sequence is pinned in the module docstring (`api.py`, verbatim):

```python
"""FastAPI app + lifespan (design D11, Implementation Detail).

Lifespan order (design, verbatim): preflight fail-fast BEFORE serving
(D1) -> store open -> saver construct + setup() (strict serde, D4 rule 5;
setup BEFORE any prune — langgraph#8549) -> retention prunes -> startup
crash-window sweep (D14) -> RAG index build (D5, best-effort per source)
-> graph compile (5.3) -> approval sweep startup pass + periodic task
(approval-expiry-settlement D3 — startup recovery is instant, the timer
only bounds in-life latency) -> in-process MCP client -> session manager
run() (D6). The endpoints land in 5.4; the graph lives at
``app.state.graph``.
"""
```

```mermaid
flowchart TD
    A[Preflight: model served?] -->|ModelNotServed| X[Boot fails, nothing serves]
    A -->|ok| B[open_store: SQLite WAL + DDL]
    B --> C[httpx client + ToolDeps]
    C --> D[saver setup + retention prunes]
    D --> E[crash-window sweep: EXECUTING/STARTED -> UNKNOWN]
    E --> F[RAG index build, best-effort per source]
    F --> G[compile graph at app.state.graph]
    G --> H[approval sweep startup pass]
    H --> I[periodic sweep task if interval > 0]
    I --> J[serving: session manager run + MCP client]
```

Three ordering facts are load-bearing, each quoted from the code:

1. **Preflight before anything.** A boot into silent fallback-everything mode is the v1 disease this stack exists to cure (`api.py`):

```python
    # D1 — fail fast BEFORE serving: an unserved model must never boot into
    # silent fallback-everything mode (the v1 H1 disease).
    try:
        await check_model_served(settings)
    except ModelNotServed as exc:
        print(f"sentinel startup FAILED preflight: {exc}", file=sys.stderr)
        raise
```

2. **Saver setup before any prune** — the LangGraph checkpoint tables are SDK-owned and `adelete_thread` never self-setups (langgraph#8549, `api.py`):

```python
        # D4 rule 5 — strict serde is injected at the SAVER CONSTRUCTOR:
        # the SDK's from_conn_string takes no serde argument and never
        # calls setup(), so the saver is constructed manually and setup()
        # is ours to run (langgraph#8549: adelete_thread never self-setups,
        # so setup MUST precede any prune).
```

3. **The sweep task is cancelled before the store closes** — "an in-flight resume can never run under a closed connection on the normal shutdown path" (`api.py`).

The httpx client gets an explicit timeout because httpx's implicit 5s default would be invisible (`api.py`):

```python
    # v11 M-1 — explicit timeout; the boot validator (config.py) guarantees
    # it sits strictly above TOOL_TIMEOUT_SECONDS, so wait_for's deadline
    # is always the effective one.
    http = httpx.AsyncClient(timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS)
```

## Preflight: the model contract

`llm/preflight.py` validates the configured model against the live server before anything else touches the LLM:

```python
"""Startup model preflight (D1).

Validates the configured ``QWEN_MODEL`` against the live server's
``/v1/models`` before anything else touches the LLM. The v1 H1 disease
(model-pin drift degrading every RCA to fallback silently) is hard-fail
here, never silent.
"""
```

| Failure | Message shape |
|---|---|
| Timeout | `LLM server timed out at {url} — is omlx running?` |
| Unreachable | `LLM server unreachable at {url} — is omlx running on :8000?` |
| Model not served | Lists configured model + served ids + the swap hint: "omlx holds one model resident at a time — the operator swaps on the LLM host; sentinel never auto-swaps" |

Preflight is also a CLI command (`python -m aiops_sentinel preflight`, exit 0/1) and the same `check_model_served` function serves both surfaces.

## HTTP surface

Every route in `api.py`, in registration order. Note the last line: the MCP mount swallows everything not registered above it.

| Method | Path | Control token | Purpose |
|---|---|---|---|
| GET | `/health` | — | Extended health (contract below) |
| POST | `/api/v1/rag/reindex` | — | Forced wholesale RAG rebuild; failed sources ride `sources_failed`, never a 5xx |
| GET | `/api/v1/executions` | — | Attempt rows joined with operations (v1 frozen field set + additive evidence) |
| GET | `/api/v1/operations` | — | Operation list with attempt summaries |
| GET | `/api/v1/operations/{operation_id}` | — | Operation detail + attempts |
| GET | `/api/v1/approvals` | — | Approval queue; `?status=` defaults to `PENDING`, never "every row" |
| POST | `/api/v1/analyze` | Yes | Drive the graph once on an event |
| POST | `/api/v1/operations/{operation_id}/reconcile` | Yes | Counter-proof verdict for an UNKNOWN operation |
| POST | `/api/v1/operations/{operation_id}/retry` | Yes | Re-invoke the frozen action, attempt N+1 |
| POST | `/api/v1/approvals/{thread_id}/acknowledge` | Yes | Record manual handling; never resumes |
| POST | `/api/v1/execute` | Yes | The six-outcome decision claim |
| — | `/` (mount) | — | MCP streamable-HTTP app (endpoint at `/mcp`) |

The control token boundary is one dependency, `require_control_token`, route-level "so the check runs BEFORE body validation — an unauthenticated caller never learns the schema" (verbatim docstring quoted in [hitl-and-execution.md](../concepts/hitl-and-execution.md)). `POST /api/v1/rag/reindex` carries no token dependency — it is a corpus rebuild, not a control-plane mutation.

Read endpoints are "pure row->schema mapping: no graph, no LLM, no mutation" with named-key envelopes — "`{"executions": [...]} is v1's FROZEN shape; the two new list endpoints follow the same posture" (`api.py`).

### Never-5xx posture — contained, not promised

The exception handler's docstring (`api.py`, verbatim) walks back the absolute claim honestly:

```python
    """v5 D5 (M6) — contain, do not promise. The never-5xx claim stays
    true exactly where it was always true: bad input -> 4xx (FastAPI's own
    HTTPException/RequestValidationError handlers take precedence — this
    handler never sees them), LLM failure -> 200 fallback (the graph maps
    LLMUnavailable). What changes: unexpected internal faults (a node
    crash, a store fault, an unmapped exception class) are caught here —
    the full traceback is logged SERVER-SIDE, the caller receives a
    structured JSON 500 with a stable body (generic detail + fresh request
    id). No internals leak. Contained and observable beats an impossible
    promise.
    """
```

| Fault class | Answer |
|---|---|
| Schema-invalid body | 422 (FastAPI, before any handler runs) |
| Malformed timestamp on analyze | 400 (`_derive_incident`) |
| LLM unavailable | 200 — the graph's fallback path |
| Unexpected internal fault | 500 with `{"detail": "internal error — see server log", "request_id": ...}` |

### /health contract

The health endpoint is extended beyond liveness — it is the visibility surface for RAG degradation (`api.py`):

```python
    return {
        "status": "ok",
        "model": settings.QWEN_MODEL,
        # Lifespan fail-fasts on ModelNotServed, so a booted app always
        # passes preflight; the flag exists for the contract + dashboards.
        "model_served": True,
        "graph": True,  # 5.3 — compiled in the lifespan; endpoints land 5.4
        "mcp_mounted": True,  # D6: structural — the mount is built at import
        "rag_chunks": rag_chunks,
        "rag_index_by_source": rag_index_by_source,
        "pending_approvals": pending_approvals,
        "operations_unknown": operations_unknown,
    }
```

`rag_index_by_source` is the degradation tell: "a source that failed at build time is absent from this map" (`api.py`). `operations_unknown` > 0 means operations awaiting reconciliation — the dashboard's reconciling warning reads it. See [observability.md](../concepts/observability.md).

### Analyze: derivation before graph

`POST /api/v1/analyze` takes the reporter's wire shape (`AnalyzeRequest`) and derives the internal `IncidentEvent` via `_derive_incident` — "v1's normalizer behavior, kept". Two facts matter at the service level:

- **The canonical fingerprint** is computed here, not in the graph: `sha256(f"{service}|{signature}|{endpoint}")[:16]`. A comment pins the boundary against the other fingerprint: "the salted openwindow derivation (handlers._incident_fp) is a DIFFERENT function and must never be conflated with this one". Both are documented in [knowledge-base.md](../concepts/knowledge-base.md).
- **The thread id scheme** follows D4 rule 2 (`_thread_id_for`): `incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]}` — "sha256 OF the fingerprint string, unique per incident instance, human-traceable".

The FastAPI-JSON unwrap in the derivation exists because of a certified failure: "The raw body's first ':' sits inside `{"detail":` — splitting it would derive the garbage signature `{"detail`, which silently defeats RAG recall (certify run 6)".

The graph internals — nodes, interrupt mechanics, the gate — are [rca-pipeline.md](../concepts/rca-pipeline.md)'s subject. The execute/acknowledge/reconcile/retry lifecycle is [hitl-and-execution.md](../concepts/hitl-and-execution.md)'s.

## MCP: the registry is the only tool list

D6's structural guarantee lives in two small modules. `tools/registry.py` (verbatim):

```python
"""Tool registry (D6) — the single source the MCP adapter (Task 4.2)
generates the server from. No hand-maintained tool list exists anywhere
else: the adapter iterates this registry, and the graph's in-process client
calls the same handlers through the protocol (the single-invocation-path
rule — there is nothing to duplicate, structurally).
"""
```

The registry holds six `ToolDef`s — `get_trace_context`, `get_service_telemetry`, `query_runbook`, `list_recent_incidents`, `build_dry_run`, `execute_remediation` — each with a Pydantic input model, output model, handler, kind (`read`/`prepare`/`mutate`), risk class, and (for the mutating entry) one reconcile handler per whitelisted action.

`tools/mcp_adapter.py` generates the MCP server from the registry, with three probe-verified contract pins (docstring, verbatim):

```python
"""MCP adapter (D6, Task 4.2) — the registry is the single source.

Generates the MCP server from ``build_registry()``: no hand-maintained tool
list exists anywhere else (the v1 divergence disease is structurally
impossible). Each ``ToolDef`` becomes one MCP tool:

- **Input schema** — synthesized from ``in_model``'s fields as FLAT
  parameters (the execute node's pinned call shape
  ``{"action", "target", "approval_id"}`` requires flat arguments; a nested
  ``{"inp": {...}}`` wrapper would break it). Constraints the model carries
  beyond types (``ge``/``le``/``min_length``) are enforced by the wrapper's
  ``model_validate`` and bridged into readable ``is_error`` results — the
  wire schema stays a truthful type-level preview (``Literal`` enums ride
  it for free).
- **Output schema** — ``out_model`` as the return annotation. The annotation
  IS the output schema (design Interfaces): a bare ``-> dict`` yields
  ``structured_content=None`` even on success, so every entry annotates a
  Pydantic model — ``test_tools_mcp`` pins the trap and the positive.
- **Deps** — resolved per call through ``deps_provider`` (api.py binds it to
  ``app.state.tool_deps``; tests inject their own). The server object is
  built at import; the deps live at request time.
"""
```

Error discipline: `registry.ToolError` is the only sanctioned tool failure, bridged to the SDK's `ToolError` so the message reaches the caller as `is_error=True` with `structured_content=None`. Anything else is a bug: "the SDK wraps it as `UnexpectedToolError` and the crash detail never reaches the client — bugs stay visible in the server log, never laundered into a plausible tool message, and never raised through the graph."

### The mount is the last route

`api.py`'s closing block — placement is load-bearing:

```python
# Mount("/", ...) matches everything, so sentinel's own routes (and the
# SDK's default docs routes) must all be registered BEFORE it — hence this
# block sits at the end of the module. The endpoint lands at /mcp via the
# SDK default streamable_http_path on the inner app; Mount("/mcp", ...)
# would double-prefix and 404. streamable_http_app() runs at import,
# before any lifespan touches session_manager (the lazy property raises
# RuntimeError otherwise — test_tools_mcp's startup-order guard pins it).
# localhost-only by default: foreign Host headers get 421 (M1's posture;
# no transport_security allowlist is configured in v2 — design D6).
mcp_server = build_mcp_server(lambda: app.state.tool_deps)
app.mount("/", mcp_server.streamable_http_app())
```

Because `Mount("/")` disables sub-app lifespan, the lifespan explicitly runs the session manager — "the line everyone forgets" (`api.py`):

```python
        # The session manager's task group must be RUNNING while
        # the app serves — Mount disables sub-app lifespan, so this run()
        # is the line everyone forgets.
```

The graph consumes the same server in-process: `Client(mcp_server, raise_exceptions=True)` opened in the lifespan. That is D6's single-invocation-path rule — HTTP callers and the graph hit one tool implementation, structurally.

## CLI

`python -m aiops_sentinel` (`cli.py`). The exit-code contract, verbatim:

```python
"""CLI — ``python -m aiops_sentinel`` (D11 layout).

Exit-code contract: 0 success, 1 guarded refusal (the CLI's vocabulary for
what HTTP answers 4xx — a refusal the guards produced: an endpoint core's
400/404/409, input-validation failures on ``analyze``), 2 runtime failure
(anything unexpected — ``main()``'s guard turns it into a one-line error,
never a traceback wall).
"""
```

| Subcommand | Shared core | Notes |
|---|---|---|
| `preflight` | `check_model_served` | Exit 0/1 |
| `reindex` | `build_rag_index(force=True)` | Prints the JSON report; degraded sources ride `sources_failed`, not the exit code |
| `analyze --file event.json` | `_derive_incident` / `_thread_id_for` + the same graph wiring as the lifespan | Prints `thread_id=` and the terminal state; `__interrupt__` prints `state=PAUSED_APPROVAL_REQUIRED` |
| `approvals [--status ...]` | `list_approvals` | Status filter "parses EXACTLY like the endpoint's `?status=`" |
| `acknowledge --thread ... --by NAME` | `acknowledge_core` | Same lifecycle as the HTTP endpoint |
| `reconcile --operation op-...` | `reconcile_core` | A verdict of `unknown` is a successful run — exit 0 |
| `retry --operation op-...` | `retry_core` | A retry that fails again is exit 0 with the updated record |

Two structural choices: the module scope stays stdlib-only ("the graph stack ... is lazy-imported INSIDE each command body — so `import aiops_sentinel.cli` (and argparse `--help`) pulls nothing heavy"), and the mutation subcommands reuse the HTTP endpoint cores — "one source of truth (the `compose_execute_decision` precedent)".

## Where to learn more

| Topic | Doc |
|---|---|
| Graph nodes, interrupt mechanics, durability | [rca-pipeline.md](../concepts/rca-pipeline.md) |
| The gate's decision table | [policy-gate.md](../concepts/policy-gate.md) |
| FTS5 corpus, retrieval, the two fingerprints | [knowledge-base.md](../concepts/knowledge-base.md) |
| Approvals, operations, reconcile/retry, the sweep | [hitl-and-execution.md](../concepts/hitl-and-execution.md) |
| Traces, ROI, dashboards consuming `/health` | [observability.md](../concepts/observability.md) |
| All `SENTINEL_*` knobs + validators | [configuration.md](../reference/configuration.md) |
| Stack design decisions (D1–D14) | [architecture.md](../dev/architecture.md) |