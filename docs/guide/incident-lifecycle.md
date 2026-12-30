# The Incident Lifecycle: Fault to Remediation

This guide traces one incident end to end across the three services: a 5xx fault in **person-api** (:8002), analysis and governed remediation by **aiops-sentinel** (:8001), and tracking plus the operator surface in **openwindow** (:8003). It is the narrative counterpart to [../dev/architecture.md](../dev/architecture.md) — repo-level design decisions (the D-numbered rules cited throughout) live there. Deep dives into each subsystem link at the end.

The full path, in one diagram:

```mermaid
sequenceDiagram
    autonumber
    participant PA as person-api (:8002)
    participant ER as SentinelErrorReporter<br/>(person-api middleware)
    participant API as aiops-sentinel (:8001)<br/>POST /api/v1/analyze
    participant G as LangGraph pipeline<br/>(correlate -> diagnose -> gate)
    participant DB as Sentinel SQLite<br/>(approvals / operations / checkpoint)
    participant LLM as Local LLM (:8000/v1)
    participant OW as openwindow (:8003)
    participant OP as Operator (dashboard)

    PA->>PA: request fails with 5xx /<br/>unhandled exception
    ER->>ER: capture status + OTel<br/>trace_id / span_id
    PA-->>PA: send original response first
    ER->>API: fire-and-forget POST /api/v1/analyze<br/>(Bearer SENTINEL_CONTROL_TOKEN)
    API->>API: _derive_incident -> IncidentEvent<br/>+ fingerprint + thread_id
    API->>G: graph.ainvoke (durability=sync)
    G->>OW: list_recent_incidents tool call<br/>(correlation window)
    G->>G: FTS5 runbook retrieval
    G->>LLM: complete_structured(LLMRCAOutput)
    LLM-->>G: RCA + citations + dry_run_action
    G->>G: validate_citations (drop + halve)
    G->>G: decide_policy (D8 table)
    G->>OW: POST /api/v1/incidents<br/>(best-effort ingest at the gate)
    OW-->>G: 201 {id, duplicate: bool}

    alt policy = AUTO (low risk + verified citation)
        G->>DB: insert operation + AUTO_APPROVED row
        G->>G: execute_remediation node
        G->>DB: re-validate approval, write-ahead EXECUTING
        G->>PA: POST /api/v1/remediation/{action}<br/>(Bearer CONTROL_TOKEN)
        PA-->>G: 2xx SUCCEEDED / 4xx FAILED / timeout UNKNOWN
        G->>OW: POST /api/v1/incidents/{id}/status<br/>{"status": "EXECUTED"}
        G->>OW: finalize: POST /api/v1/incidents/{id}/roi
    else policy = APPROVAL_REQUIRED
        G->>DB: insert operation PENDING + approval PENDING (TTL)
        G->>G: interrupt(ApprovalInterruptPayload)
        API-->>ER: AnalyzeResponse (paused, provisional roi)
        OP->>OW: GET /dashboard/approvals/ (proxy)
        OW->>API: GET /api/v1/approvals?status=PENDING
        OP->>OW: POST /dashboard/approvals/{thread_id}/decision/<br/>{approved, approved_by}
        OW->>API: POST /api/v1/execute (claim-first)
        API->>DB: claim_approval (PENDING -> APPROVED/REJECTED,<br/>WHERE expires_at > now)
        API->>G: Command(resume=ApprovalDecision)
        G->>DB: verify claimed row (never re-decide)
        G->>PA: execute_remediation (same path as AUTO)
        G->>OW: incident EXECUTED + roi write-back
    else policy = MANUAL_REVIEW
        G->>OW: ingest only; no operation, no execution
        G->>OW: finalize: roi write-back
    end

    opt outcome UNKNOWN (timeout / mid-flight 5xx)
        OP->>OW: POST /dashboard/operations/reconcile/
        OW->>API: POST /api/v1/operations/{id}/reconcile
        API->>PA: reconcile probe via telemetry counters
        API->>DB: UNKNOWN -> SUCCEEDED (applied) or stays UNKNOWN
    end
```

## Incident lifecycle states

The openwindow incident carries only two statuses — everything else lives on Sentinel's rows:

```mermaid
stateDiagram-v2
    state "openwindow Incident" as inc {
        [*] --> NEW: ingest (201)
        NEW --> EXECUTED: graph execute node,<br/>POST /api/v1/incidents/{id}/status
        EXECUTED --> EXECUTED: idempotent re-write
    }
```

Decisions and execution outcomes live on Sentinel rows, each with a single writer:

```mermaid
stateDiagram-v2
    state "approval_requests (D9)" as ap {
        [*] --> PENDING: policy_gate (approval path)
        [*] --> AUTO_APPROVED: policy_gate (AUTO synthesizes)
        PENDING --> APPROVED: claim_approval (execute endpoint)
        PENDING --> REJECTED: claim_approval (execute endpoint)
        PENDING --> EXPIRED: TTL miss / expiry sweep
        PENDING --> ACKNOWLEDGED: acknowledge endpoint
    }
    state "operations (D14)" as op {
        [*] --> OPENDING: policy_gate insert-if-absent
        OPENDING --> EXECUTING: write-ahead (guarded)
        EXECUTING --> SUCCEEDED: 2xx side effect
        EXECUTING --> FAILED: definitive pre-effect error
        EXECUTING --> UNKNOWN: timeout / mid-flight 5xx
        UNKNOWN --> SUCCEEDED: reconcile proves applied
        OPENDING --> REJECTED
        OPENDING --> EXPIRED
        OPENDING --> ACKNOWLEDGED
    }
```

---

## Stage 1 — The fault occurs in person-api

A worker request completes with a 5xx status, or handler code raises an unhandled exception. Nothing in the request path is AIOps-aware yet: the fault is just an ASGI response with status >= 500.

## Stage 2 — error_reporter fires (5xx only) with OTel trace identity

`SentinelErrorReporterMiddleware` (`services/person-api/app/error_reporter.py`) is raw ASGI middleware sitting inside `RequestIdMiddleware` and outside the concurrency limiter, so it even sees limiter-rejected 503s. It captures the OTel span context (the FastAPI instrumentor guarantees a real trace identity by this layer), wraps `send` to record the status and first 2048 bytes of the error body, and — **after** the original response has been sent — spawns a fire-and-forget report task. 4xx is never reported; `SENTINEL_URL` unset is a complete no-op.

`services/person-api/app/error_reporter.py`:

```python
        span_ctx = trace.get_current_span().get_span_context()
        trace_id = f"{span_ctx.trace_id:032x}" if span_ctx.is_valid else None
        span_id = f"{span_ctx.span_id:016x}" if span_ctx.is_valid else None
```

The report task posts to `$SENTINEL_URL/api/v1/analyze` with a 30-second timeout, presents the shared control-plane token when configured, and swallows every failure ("Logged and swallowed. No retries in v1.").

**Contract crossing the boundary** — the reporter's event, which is byte-compatible with Sentinel's `AnalyzeRequest` (`services/aiops-sentinel/aiops_sentinel/graph/state.py`):

```python
    return {
        "service": SERVICE_NAME,
        "method": scope.get("method"),
        "path": scope.get("path"),
        "status_code": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "request_id": request_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "error_detail": detail,
    }
```

`error_detail` is the exception's `Type: message` text (or the response body); it is the sole source of the error signature downstream.

## Stage 3 — Sentinel analyze: derive, fingerprint, thread

`POST /api/v1/analyze` is the graph's only entry point (`services/aiops-sentinel/aiops_sentinel/api.py`), gated by `require_control_token`. The handler never 5xxs for content: a malformed timestamp 400s, and every LLM failure rides the graph's fallback path.

`_derive_incident` normalizes the wire event into an `IncidentEvent`. Key logic — the signature split and the canonical fingerprint:

`services/aiops-sentinel/aiops_sentinel/api.py`:

```python
    if ":" in effective:
        signature = effective.split(":", 1)[0].strip() or "unknown"
        error_type: str | None = signature if signature != "unknown" else None
    else:
        signature = effective.strip() or "unknown"
        error_type = None
```

```python
    fingerprint = hashlib.sha256(
        f"{service}|{signature}|{endpoint or ''}".encode()
    ).hexdigest()[:16]
```

Before the split, a FastAPI-style `{"detail": "..."}` body is unwrapped — otherwise the signature would derive as the garbage `{"detail"`. A blank `trace_id` becomes `synthetic-{uuid4hex}`. The thread id is deterministic in shape and unique per incident instance: `incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]}`.

The handler stamps `received_at` (the server clock at analyze entry — ROI's measurement basis) and invokes the graph with `durability=DURABILITY` (`"sync"`, pinned in `graph/workflow.py`): the checkpoint is written before each step returns, so a crash between steps can never lose a decision.

**Graph state at invocation** (`GraphState`, `services/aiops-sentinel/aiops_sentinel/graph/state.py`): `thread_id`, `incident: IncidentEvent`, `received_at`. Everything else starts empty.

## Stage 4 — The graph pipeline: correlate, retrieve, diagnose

Topology (`services/aiops-sentinel/aiops_sentinel/graph/workflow.py`): `correlate_and_retrieve -> diagnose_rca -> policy_gate -> (execute_remediation | finalize)`.

### 4a. correlate_and_retrieve

The node calls openwindow's recent-incidents feed through the **in-process MCP tool** (`list_recent_incidents`) — the same single invocation path the MCP mount exposes — and groups history by fingerprint within `CORRELATION_WINDOW_SECONDS`. Failure degrades to empty history (`degraded=True`); the analysis never fails because the tracker is down. It then composes the retrieval query from symptom terms and hits FTS5:

`services/aiops-sentinel/aiops_sentinel/graph/nodes.py`:

```python
        terms = [state.incident.error_signature, *_signature_variants(state.incident.error_signature)]
        if state.incident.service:
            terms.append(state.incident.service)
        if state.incident.endpoint:
            terms.append(state.incident.endpoint)
        chunks = await retriever.search(" ".join(terms), settings.RAG_TOP_K)
```

`Fts5Retriever` (`services/aiops-sentinel/aiops_sentinel/rag/index.py`) sanitizes the raw query internally — raw text never reaches `MATCH`. State gains `correlation` (real distinct signature/service counters plus `related_incident_fps`) and `retrieved_chunks`.

### 4b. diagnose_rca — LLM RCA with citations

The node asks the local LLM for a structured RCA. The prompt carries the incident JSON, the correlation summary, and retrieved chunks as nameable `{chunk_id, doc_id, section, body_excerpt}` objects; the system prompt restricts `dry_run_action` to the whitelist (`flush_cache`, `reset_pool`, `manual_review`) and forbids invented chunk ids. LLM unavailability produces a server-constructed fallback RCA (`root_cause="llm_unavailable"`, confidence 0.0, `manual_review`) — never model-invented degraded state.

Citations are then validated server-side (D5): each chunk citation whose quote is not a verbatim substring of the indexed body is dropped, and each drop **halves** confidence. If all chunk citations fail, the node forces `manual_review` (D8 row 4 is enforced here, not at the gate). A non-`manual_review` action triggers the `build_dry_run` tool, which previews the mutation against live person-api telemetry.

**Contract out of the node** — `RCAResult` (adds server-owned `verified`, `fallback`, `fallback_reason` to the strict `LLMRCAOutput` the LLM had to fill) and `DryRunPayload {action, target, preview, reversible}`.

## Stage 5 — The policy gate decides

`decide_policy` (`services/aiops-sentinel/aiops_sentinel/policy.py`) is a pure function of the RCA — no I/O, no LLM, no randomness — which is what makes gate re-execution on resume safe. The whitelist is the risk map:

`services/aiops-sentinel/aiops_sentinel/policy.py`:

```python
_ACTION_RISK: dict[str, str] = {
    "flush_cache": "low",
    "reset_pool": "high",  # affects shared pool state
}
_ACTION_WHITELIST: frozenset[str] = frozenset(_ACTION_RISK)
```

First match wins:

| # | Condition | Decision |
|---|-----------|----------|
| 1 | action not whitelisted | `MANUAL_REVIEW` |
| 2 | risk `high` (`reset_pool`) | `APPROVAL_REQUIRED` |
| 3 | RCA is a fallback | `MANUAL_REVIEW` (before the confidence row, deliberately) |
| 5 | confidence < `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` (default 0.6) | `APPROVAL_REQUIRED` |
| 6 | whitelisted low-risk + confidence >= threshold + at least one verified chunk citation | `AUTO` |
| 7 | fail-safe default (e.g. zero citations) | `MANUAL_REVIEW` |

(Row 4 — all citations failed — is enforced upstream in `diagnose_rca` and arrives as row 1.)

The gate node then does the durable writes. Before any of them it checks for a prior approval/operation row on the thread (a resume replay must not re-push ingest), then:

- Pushes the incident to openwindow (best effort — every policy path lands the incident with its policy outcome).
- Inserts the operation row (`insert_operation_if_absent`, keyed on `thread_id` UNIQUE) with the **frozen** dry-run payload and evidence JSON.
- `AUTO`: synthesizes an `AUTO_APPROVED` approval row (`approved_by="policy"`) so every execution is authorized by a row, and proceeds to execution without interrupting.
- `APPROVAL_REQUIRED`: inserts a `PENDING` row with a TTL (`expires_at = created + SENTINEL_APPROVAL_TTL_MINUTES`), persists the ingested incident id on the row, and interrupts.

## Stage 6 — HITL approval: interrupt, queue, claim, resume

### The interrupt

`services/aiops-sentinel/aiops_sentinel/graph/nodes.py`:

```python
        resume_value = interrupt(
            payload.model_dump(mode="json"), response_schema=ApprovalDecision
        )
        decision_in = ApprovalDecision.model_validate(resume_value)
```

The pause is durable: the graph is compiled against `AsyncSqliteSaver` with strict serde (`JsonPlusSerializer(allowed_msgpack_modules=None)`), so the interrupted state survives process restarts. The `/analyze` response for a paused run reports `policy_mode="APPROVAL_REQUIRED"`, an `ApprovalSummary` with `expires_at` read from the row, `execution=null`, and a **provisional** ROI (approval wait still 0 — `compute_roi` never writes).

### The queue

Approval items are served by `GET /api/v1/approvals`, composed from the row + operation alone (no checkpoint access). The dashboard renders it through openwindow's server-side proxy (`GET /dashboard/approvals/` -> Sentinel `?status=PENDING`) — the browser never fetches :8001 directly, so the whole dashboard stays same-origin.

### The decision: claim-first

The operator approves or rejects via openwindow's decision proxy (`POST /dashboard/approvals/<thread_id>/decision/`, CSRF-protected, thread_id validated against `^incident-[0-9a-f]{16}-[0-9a-f]{8}$`), which posts Sentinel's v2 body `{thread_id, approved, approved_by, note}` to `POST /api/v1/execute`. The decision is one guarded SQL claim — the TTL is enforced by the claim itself, against the DB row:

`services/aiops-sentinel/aiops_sentinel/store/approvals.py`:

```python
        UPDATE approval_requests
           SET status = ?, decided_at = ?, approved_by = ?, note = ?
         WHERE thread_id = ? AND status = 'PENDING' AND expires_at > ?
```

`compose_execute_decision` resumes the graph (`Command(resume=...)`) **only when the claim landed**; on a miss it disambiguates with one follow-up read and never resumes. The response is the six-outcome lifecycle: `EXECUTED | REJECTED | EXPIRED | ALREADY_DECIDED | NOT_FOUND | IN_PROGRESS` — always HTTP 200 for valid requests. A second decision can never land (D9): the re-decide in the E2E test resolves to `ALREADY_DECIDED` with the attempt count unchanged.

On resume, LangGraph re-executes the gate node from the top. The gate never writes the decision — it re-reads the claimed row and lets the row decide; a defensive expiry path settles the operation if the row is no longer `APPROVED`/`REJECTED`.

## Stage 7 — Whitelisted execution against person-api

The `execute_remediation` node calls the `execute_remediation` MCP tool in-process with `{action, target, approval_id: thread_id}`. The handler (`services/aiops-sentinel/aiops_sentinel/tools/handlers.py`) runs a strict order:

1. Whitelist re-check (defense in depth; the set is `policy._ACTION_WHITELIST`).
2. Server-side approval re-validation: row exists, status in `("APPROVED", "AUTO_APPROVED")`, and **action/target match** the approval — the caller's `approval_id` is a claim, the row decides.
3. Operation consult: `SUCCEEDED` short-circuits idempotently; live `EXECUTING` is a conflict; terminal rows are never resurrected; `UNKNOWN` re-runs only with a stored `not_applied` verdict.
4. TTL gates the **first** execution only (the operation record authorizes retries, not the approval window).
5. Write-ahead `EXECUTING` (guarded transition), then an attempt row (`attempt_no = max+1`).
6. The side effect — the only timeout-wrapped call in the tool surface:

`services/aiops-sentinel/aiops_sentinel/tools/handlers.py`:

```python
    url = (
        f"{deps.settings.PERSON_API_URL}/api/v1/remediation/{operation['action']}"
    )
    headers: dict[str, str] = {}
    if deps.settings.CONTROL_TOKEN:
        headers["Authorization"] = f"Bearer {deps.settings.CONTROL_TOKEN}"
```

Outcome mapping: 2xx -> `SUCCEEDED`; definitive pre-effect errors (4xx, connect failures) -> `FAILED`; timeout or mid-flight 5xx -> `UNKNOWN` ("outcome unproven; reconcile required"). The frozen operation fields — not caller args — drive the POST.

On the far side, person-api's `POST /api/v1/remediation/{action}` (`services/person-api/app/remediation.py`) is its only mutating endpoint, gated by `require_control_token` **before** the whitelist check (unconfigured -> 503 fail-closed; bad credential -> 401). `flush_cache` clears the cache store; `reset_pool` disposes pooled connections and resets the concurrency semaphore. Each bumps a monotonic counter (`flush_count` / `reset_count`) exposed through telemetry — the proof surface reconciliation uses, because idle telemetry alone cannot prove application.

**Contract back to the graph**: an `ExecutionRecord` (attempt id, operation id, `attempt_no`, `mode: auto|approved`, `status`, `duration_ms`) — and, on success, the graph writes the incident's only status flip:

`services/aiops-sentinel/aiops_sentinel/graph/nodes.py`:

```python
        url = f"{settings.OPENWINDOW_URL}/api/v1/incidents/{incident_id}/status"
        try:
            resp = await http.post(url, json={"status": "EXECUTED"})
```

openwindow's guarded route accepts only `{"status": "EXECUTED"}`, is idempotent on an already-`EXECUTED` row, and the node treats any non-200 as a warning: "the operation record remains the outcome of record." The graph's execute node is the **sole** incident-status writer.

### Duplicate absorption at ingest (stage 5's push, in detail)

The gate's best-effort push (`POST {OPENWINDOW_URL}/api/v1/incidents`, payload `{root_cause, confidence, target_resource, citations, raw_log, policy_mode, policy_reason, dry_run_payload}`) lands in `ingest_incident` (`apps/openwindow/openwindow/incidents/views.py`). Beyond shape validation (never a 500 on bad input), it enforces a 10-minute idempotency guard on the exact `(root_cause, target_resource)` pair, serialized under an in-process lock:

`apps/openwindow/openwindow/incidents/views.py`:

```python
            if duplicate:
                # v6 D2 — the absorption is RECORDED, never materialized:
                # one append-only ledger row referencing the original. No
                # marker incident row: the guard's own SELECT above would
                # match a marker and chain subsequent duplicates into it.
                DuplicateHit.objects.create(incident=duplicate)
```

Absorption returns 201 with the **existing** incident's id and `"duplicate": true` — Sentinel handles any 201 identically, so the incident id stays stable across repeated faults with the same RCA within the window. This is why the E2E approval-retry loop "never forks the tracker."

## Stage 8 — ROI measurement and write-back

The `finalize` node runs on every terminal path (AUTO, approved, rejected, expired, manual review):

`services/aiops-sentinel/aiops_sentinel/graph/nodes.py`:

```python
    async def finalize(state: GraphState) -> dict[str, Any]:
        roi = await compute_roi(db, state)
        if state.incident_id is None:
            # ingest failed -> no incident to key on
            roi.writeback_status = "not_attempted"
        else:
```

`compute_roi` (`services/aiops-sentinel/aiops_sentinel/roi.py`) measures against real numbers:

- `manual_base_minutes` — the top-cited runbook chunk's `manual_triage_base_minutes` frontmatter, else `FALLBACK_BASE_MINUTES` (180).
- `agent_seconds` — wall time from `received_at` (server clock at analyze entry, never the event's own timestamp), minus `approval_wait_seconds` (`decided_at - created_at` from the approval row), floored at 0.
- Estimate — `clamp(base + 15*max(0, sigs-1) + 20*max(0, svcs-1) + 60*confidence, 5, 480)`.
- `outcome` — derived purely from state: `executed | rejected | expired | manual_review | not_executed` (non-executed outcomes suppress the savings headline at presentation).

`write_back_roi` posts `{"roi": {...}}` to `POST /api/v1/incidents/{id}/roi` with the response status **checked** — one retry on 5xx/transport failure, then `writeback_status = "failed"`; it returns False, never raises. One honest wrinkle: the payload is serialized before the status flag is updated, so the ROI **stored** in openwindow always carries `writeback_status="not_attempted"` — pinned by the E2E test ("finalize POSTs the roi BEFORE flipping the flag — v2's honest record").

## Stage 9 — Dashboard reconciliation

By now the openwindow dashboard reconciles three views, all fed by server-side proxies (the browser stays same-origin; mutator proxies present the control-plane token):

- **Incidents** (`GET /dashboard/data/`): status `NEW` or `EXECUTED`, plus the stored ROI.
- **Approvals / decision history**: `GET /dashboard/approvals/` (PENDING) and `GET /dashboard/decisions/` (`REJECTED,EXPIRED,ACKNOWLEDGED`).
- **Reconciliation queue**: `GET /dashboard/operations/` (operations in `UNKNOWN` only).

Reconciliation is operator-driven — "There is NO timer and no automatic reconcile/retry." `POST /dashboard/operations/reconcile/` proxies to Sentinel's `POST /api/v1/operations/{operation_id}/reconcile`, which runs the mutating tool's declared reconcile handler against the authoritative target: `flush_cache`/`reset_pool` compare person-api's live telemetry counters against the frozen dry-run `*_before` values. The verdict transitions the operation through guarded states: `applied=True` is the **only** path out of `UNKNOWN` (-> `SUCCEEDED`); `applied=False` stays `UNKNOWN` but becomes retry-eligible; `applied=None` (target unreachable) leaves the dashboard flag standing. `POST /dashboard/operations/retry/` re-invokes the same frozen action under the same operation (`attempt_no` increments) — guarded to `FAILED`, or `UNKNOWN` with a stored `not_applied` verdict, and authorized by the approval row (`APPROVED`/`AUTO_APPROVED`), never by the approval TTL.

---

## Data contract summary

| Boundary | Payload / fields |
|---|---|
| person-api -> Sentinel | `AnalyzeRequest`: service, method, path, status_code, timestamp, request_id, trace_id, span_id, error_detail (+ `Authorization: Bearer`) |
| Sentinel -> openwindow ingest | `{root_cause, confidence, target_resource, citations, raw_log, policy_mode, policy_reason, dry_run_payload?}` -> 201 `{id, duplicate}` |
| Gate interrupt | `ApprovalInterruptPayload`: thread_id, operation_id, incident_fp, service, action, target, risk_class, confidence, rca_summary, citations, dry_run, expires_at |
| Resume value | `ApprovalDecision`: approved, approved_by, note |
| Dashboard -> Sentinel execute | `ExecuteRequest {thread_id, approved, approved_by, note}` -> `ExecuteResponse {status, operation_id, operation_status, execution, detail}` |
| Sentinel -> person-api | `POST /api/v1/remediation/{action}` (+ `Authorization: Bearer`) -> `{action, applied_at, ...counters}` |
| Graph execution record | `ExecutionRecord`: execution_id, operation_id, attempt_no, mode, status, duration_ms, ... |
| Sentinel -> openwindow ROI | `POST /api/v1/incidents/{id}/roi` with `RoiReport` (manual_base_minutes, agent_seconds, tool_seconds, approval_wait_seconds, distinct_* counters, time_saved_minutes, adjustment_factors, writeback_status, outcome) |
| Sentinel -> openwindow status | `POST /api/v1/incidents/{id}/status` with `{"status": "EXECUTED"}` only |

## Where to learn more

| Topic | Doc |
|---|---|
| Repo-level design and the D-numbered rules | [Architecture](../dev/architecture.md) |
| RCA pipeline internals (LLM contract, citation validation, FTS5 retrieval) | [RCA pipeline](../concepts/rca-pipeline.md) |
| The policy decision table and whitelist philosophy | [Policy gate](../concepts/policy-gate.md) |
| Interrupt mechanics, claim protocol, execution guards | [HITL and execution](../concepts/hitl-and-execution.md) |
| Runbook corpus, chunking, `manual_triage_base_minutes` | [Knowledge base](../concepts/knowledge-base.md) |
| Metrics, log events, and the operation/execution surfaces | [Observability](../concepts/observability.md) |
| person-api endpoints, telemetry counters, remediation surface | [person-api](../services/person-api.md) |
| Sentinel API, graph compilation, MCP mount | [aiops-sentinel](../services/aiops-sentinel.md) |
| openwindow dashboard, proxies, ingest guard | [openwindow](../services/openwindow.md) |