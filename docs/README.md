# sentinel-ops Documentation

Technical documentation for the sentinel-ops monorepo: three services (person-api, aiops-sentinel, openwindow), the RCA pipeline that connects them, and the operational surface (scripts, configuration, testing).

Two documents sit outside this tree and predate it:

- [dev/architecture.md](dev/architecture.md) — the design source of truth. Every doc here complements it; where they touch the same ground, architecture.md wins and this tree links rather than re-explains.
- [USER_GUIDE.md](../USER_GUIDE.md) (repo root) — hands-on usage: fault scenarios, approvals, ROI walkthroughs.

## Guides

Entry points. Start here if you are new to the repo.

| Doc | Covers |
|---|---|
| [guide/getting-started.md](guide/getting-started.md) | Prerequisites, `uv sync`, launching the three-service stack, first incident end to end |
| [guide/incident-lifecycle.md](guide/incident-lifecycle.md) | The full path of one incident: fault → telemetry → ingest → RCA → policy gate → approval → execution → ROI |

## Concepts

How the system behaves. Each doc owns one mechanism and links forward for the rest.

| Doc | Covers |
|---|---|
| [concepts/rca-pipeline.md](concepts/rca-pipeline.md) | The LangGraph pipeline: ingest, correlate, diagnose, citation validation, confidence halving |
| [concepts/knowledge-base.md](concepts/knowledge-base.md) | The RAG corpus: chunking, indexing, retrieval, the reindex endpoint |
| [concepts/policy-gate.md](concepts/policy-gate.md) | The action whitelist: which remediation actions may execute, and why |
| [concepts/hitl-and-execution.md](concepts/hitl-and-execution.md) | Human-in-the-loop approvals, the control token, execution attempts, reconciliation of UNKNOWN outcomes |
| [concepts/observability.md](concepts/observability.md) | OpenTelemetry tracing, the error reporter path, latency SLOs |

## Services

Per-service reference: endpoints, internal structure, and the design decisions each service embodies.

| Doc | Covers |
|---|---|
| [services/person-api.md](services/person-api.md) | FastAPI telemetry service: the 200K-worker dataset, concurrency limits, cache, remediation mutators |
| [services/aiops-sentinel.md](services/aiops-sentinel.md) | The AI Ops engine: boot sequence, graph nodes, MCP tool mount, state and retention |
| [services/openwindow.md](services/openwindow.md) | The Django dashboard: approval queue, decision proxies, raw-log retention |

## Reference

Knobs and commands, transcribed from the source.

| Doc | Covers |
|---|---|
| [reference/configuration.md](reference/configuration.md) | Every settings field and env var in all three services, the boot-refusing validators, the shared control token |
| [reference/scripts-and-operations.md](reference/scripts-and-operations.md) | The seven operational scripts: launch/kill, LLM probe, dataset load, latency bench, test runner, certification |

## Testing

| Doc | Covers |
|---|---|
| [testing/testing-strategy.md](testing/testing-strategy.md) | The five gating suites, the no-mock boundary, the chaos harness, live E2E, end-gate certification |

## Reading paths

```mermaid
graph LR
  GS[getting-started] --> LC[incident-lifecycle]
  LC --> RCA[rca-pipeline]
  RCA --> KB[knowledge-base]
  RCA --> PG[policy-gate]
  PG --> HITL[hitl-and-execution]
  HITL --> CFG[configuration]
  GS --> OPS[scripts-and-operations]
  OPS --> TST[testing-strategy]
```

| You want to... | Read |
|---|---|
| Get the stack running | [getting-started.md](guide/getting-started.md), then [scripts-and-operations.md](reference/scripts-and-operations.md) |
| Understand what happens to an incident | [incident-lifecycle.md](guide/incident-lifecycle.md), then the concepts docs in pipeline order |
| Change a knob safely | [configuration.md](reference/configuration.md) — check the boot-refusing validators first |
| Approve or wire a new remediation action | [policy-gate.md](concepts/policy-gate.md), then [hitl-and-execution.md](concepts/hitl-and-execution.md) |
| Cut a release | [testing-strategy.md](testing/testing-strategy.md) — certify.py is the end gate |

## Conventions

- Code excerpts are verbatim from the source and labeled with their file path; where code and docs disagree, the disagreement is flagged in-place rather than smoothed over.
- Diagrams are mermaid, embedded in the doc they describe.
- Design rationale (the "why") lives in [dev/architecture.md](dev/architecture.md) and the `openspec/` change archives; these docs describe the "what" and "how".