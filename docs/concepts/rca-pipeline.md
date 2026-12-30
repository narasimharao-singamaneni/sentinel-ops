# The RCA Pipeline

The RCA pipeline is the LangGraph engine inside `aiops-sentinel`: it turns one incident event (posted to `POST /api/v1/analyze`) into a root-cause analysis, a policy disposition, an optional remediation execution, and an ROI report — across five nodes wired into a single compiled graph. Its design decisions live in [architecture.md](../dev/architecture.md) (D3 topology, D4 durability, D5 citations, D7 LLM boundary); this doc walks the implementation.

Everything below lives under `services/aiops-sentinel/aiops_sentinel/`:

| File | Role |
|---|---|
| `graph/workflow.py` | Topology, conditional edge, saver construction (strict serde), `DURABILITY` constant |
| `graph/state.py` | `GraphState` and every Pydantic schema (single source — state and API families never mix) |
| `graph/nodes.py` | The five node bodies, built by `build_graph_nodes` with constructor-injected deps |
| `llm/client.py` | `complete_structured` — the only path to the LLM |
| `policy.py` | The decision table (covered in [policy-gate.md](policy-gate.md)) |
| `rag/index.py` | Retrieval + citation validation (covered in [knowledge-base.md](knowledge-base.md)) |
| `roi.py` | ROI math + checked write-back (covered in [observability.md](observability.md)) |

## Topology

Five nodes, one conditional edge, wired in `build_graph` (`graph/workflow.py`):

```mermaid
graph TD
    START((START)) --> CR[correlate_and_retrieve]
    CR --> DR[diagnose_rca]
    DR --> PG[policy_gate]
    PG -->|"AUTO (no approval)"| EX[execute_remediation]
    PG -->|"approved resume"| EX
    PG -->|"MANUAL_REVIEW / rejected / expired"| FIN[finalize]
    EX --> FIN
    FIN --> END((END))
    PG -.->|"interrupt() on APPROVAL_REQUIRED"| PAUSE[paused checkpoint]
    PAUSE -.->|"Command(resume=...)"| PG
```

The wiring is declarative:

```python
    builder = StateGraph(GraphState)
    builder.add_node("correlate_and_retrieve", nodes["correlate_and_retrieve"])
    builder.add_node("diagnose_rca", nodes["diagnose_rca"])
    builder.add_node("policy_gate", nodes["policy_gate"])
    builder.add_node("execute_remediation", nodes["execute_remediation"])
    builder.add_node("finalize", nodes["finalize"])

    builder.add_edge(START, "correlate_and_retrieve")
    builder.add_edge("correlate_and_retrieve", "diagnose_rca")
    builder.add_edge("diagnose_rca", "policy_gate")
    builder.add_conditional_edges(
        "policy_gate",
        _route_after_gate,
        {"execute_remediation": "execute_remediation", "finalize": "finalize"},
    )
    builder.add_edge("execute_remediation", "finalize")
    builder.add_edge("finalize", END)
```

The fan-out after the gate is the D8 decision, evaluated on the typed state:

```python
def _route_after_gate(state: GraphState) -> str:
    """The D8 conditional edge, evaluated on the typed state. ``policy``
    is always present here (policy_gate's every return path sets it); the
    AUTO case carries ``approval is None`` by construction — the gate
    returns no approval dict on AUTO."""
    policy = state.policy
    if policy is None:
        return "finalize"  # unreachable by topology; fail-safe to finalize
    if state.approval is None and policy.mode == "AUTO":
        return "execute_remediation"
    if state.approval is not None and state.approval.approved:
        return "execute_remediation"
    return "finalize"
```

`APPROVAL_REQUIRED` is the only mode that interrupts: the gate pauses mid-node via `interrupt()`, the checkpoint holds the state, and a later `Command(resume=...)` re-executes the gate from the top (idempotent by construction — see [policy-gate.md](policy-gate.md) and [hitl-and-execution.md](hitl-and-execution.md)).

## The typed state contract

Every node reads a typed `GraphState` and returns a partial-update dict of `model_dump(mode="json")` values (`graph/nodes.py` module docstring):

```python
"""The five graph nodes (design D3 topology; node bodies D2-D10).

Every node reads a TYPED :class:`GraphState` (langgraph validates channel
values against the schema on the way in) and returns ``model_dump(mode=
"json")`` dicts — the strict-msgpack saver (``allowed_msgpack_modules=
None``) blocks Pydantic instances in channel values, so the boundary dumps
and the read side revalidates (D4 rule 5; probe-verified, behavioral test
in test_graph pins the degradation).

Deps arrive by construction (D12): ``build_graph_nodes`` closes over the
store connection, the LLM protocol, the retriever, the in-process MCP
client, Settings, and the HTTP client — nothing patches internals.
"""
```

The state schema (`graph/state.py`):

```python
class GraphState(BaseModel):
    """The graph's typed state. Nodes return partial updates (dicts)."""

    thread_id: str  # D4 rule 2 — set by the /analyze handler; immutable per
    #   thread; nodes reach it without a RunnableConfig parameter
    incident: IncidentEvent
    correlation: Correlation | None = None
    retrieved_chunks: list[RetrievedChunk] = []
    rca: RCAResult | None = None
    policy: PolicyDecision | None = None
    approval: ApprovalDecision | None = None  # populated on resume
    operation_id: str | None = None  # D14 — pointer to the operations row;
    #   set by policy_gate, read by the execute path; the record itself is
    #   fetched from the store, not carried
    dry_run: DryRunPayload | None = None
    received_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )  # v3 D1 — the server clock at analyze entry (stamped EXPLICITLY by
    #   every analyze entry point: api.py::analyze_endpoint and
    #   cli.py::cmd_analyze). The basis of ROI's agent_seconds; the event's
    #   own timestamp is never the measurement basis. The factory is the
    #   safety net for a future entry point that forgets the explicit stamp
    #   (construction time ≈ request time — honest, never a missing-value
    #   crash inside compute_roi).
    incident_id: str | None = None  # openwindow incident id — v1's exact
    #   form (stringified int); set by the best-effort ingest at the policy
    #   gate (v3 D3 — before the interrupt, so pending-approval incidents
    #   land with their policy outcome), None when ingest failed (tracker
    #   visibility degrades, the analysis never does). On the APPROVAL path
    #   the id is ALSO persisted on the approval row — an interrupted node's
    #   update never lands, and the resume replay re-reads it from the row.
    execution: ExecutionRecord | None = None
    roi: RoiReport | None = None
    degraded: bool = False  # any fallback engaged
```

Three channels carry cross-service handles: `thread_id` (the analysis key, shaped `incident-{fp_digest}-{uuid8}` by the analyze endpoint), `operation_id` (the D14 durable record — the row lives in the store, not in state), and `incident_id` (openwindow's id, set by the best-effort ingest push at the gate).

## Durability and strict serde

Two hard pins sit in `graph/workflow.py`:

```python
# D4 — durability mode for every invoke/resume. Exported for the API layer
# (5.4) to import at each call site; never inline the literal there.
# LangGraph accepts a typo'd durability string SILENTLY (no validation), so
# the constant + this assertion are the only guard (tasks.md 5.3).
DURABILITY = "sync"
assert DURABILITY == "sync", "D4 pins sync durability — see graph/workflow.py"
```

Every `ainvoke`/`aupdate_state` call site passes `DURABILITY` — never the literal. `"sync"` writes the checkpoint *before* the step returns, so a crash between steps cannot lose the decision.

The second pin is the checkpointer's serializer (`make_saver`):

```python
def make_saver(conn: aiosqlite.Connection):
    """Strict-msgpack saver construction (D4 rule 5). The SDK's
    ``from_conn_string`` takes no serde argument and never calls
    ``setup()`` — constructing manually is how strict serde gets injected,
    and ``setup()`` is ours to run (langgraph#8549: ``adelete_thread``
    never self-setups, so setup MUST precede any prune). Import kept
    local so importing this module stays cheap for the state-only
    consumers."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    return AsyncSqliteSaver(
        conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None)
    )
```

`allowed_msgpack_modules=None` blocks Pydantic instances from riding checkpoint channels — the reason nodes dump at the boundary and revalidate on read. It is also why a crash mid-approval cannot resume into a state the schema never allowed.

## Node 1: correlate_and_retrieve

Two jobs: group the correlation window, and retrieve runbook chunks.

**History fetch** goes through the in-process MCP tool (`list_recent_incidents`) — D6's single invocation path — and *never* fails the graph:

```python
        history: list[Any] = []
        try:
            res = await client.call_tool(
                "list_recent_incidents",
                {"window_seconds": settings.CORRELATION_WINDOW_SECONDS},
            )
            if res.is_error:
                log.warning(
                    "correlate: list_recent_incidents failed (%s) — empty "
                    "history, degraded",
                    _result_error_text(res),
                )
                degraded = True
            else:
                history = RecentIncidents.model_validate(res.structured_content).incidents
        except Exception as exc:  # noqa: BLE001 — never crash the graph here
            log.warning(
                "correlate: incident history unavailable (%r) — empty "
                "history, degraded",
                exc,
            )
            degraded = True
```

**Counters are real** (the v1 M9 fix — v1 hardcoded both distinct counters to 1, so ROI's adjustment terms could never fire):

```python
        correlation = Correlation(
            window_events=len(history) + 1,
            distinct_error_signatures=len(
                {state.incident.error_signature} | {i.signature for i in history}
            ),
            distinct_services=len(
                {state.incident.service} | {i.service for i in history}
            ),
            related_incident_fps=sorted(
                fp for fp, members in groups.items() if len(members) >= 2
            ),
        )
```

The current incident counts in every counter (it *is* an event in the window); `related_incident_fps` lists only fingerprints that **recurred** (>= 2 incidents sharing one) — a one-off historical incident is context, not a relative.

**Retrieval** composes symptom terms from state and hands a RAW string to the retriever — sanitization is the retriever's job (see [knowledge-base.md](knowledge-base.md)):

```python
        # (3) FTS5 retrieval. The query is a RAW string — Fts5Retriever
        # sanitizes internally (D5: raw text NEVER reaches MATCH). Terms:
        # the error signature + its case variants + service + endpoint
        # (the design's "symptom terms" composed from state).
        terms = [state.incident.error_signature, *_signature_variants(state.incident.error_signature)]
        if state.incident.service:
            terms.append(state.incident.service)
        if state.incident.endpoint:
            terms.append(state.incident.endpoint)
        chunks = await retriever.search(" ".join(terms), settings.RAG_TOP_K)
```

`_signature_variants` adds snake_case/CamelCase spellings of the error signature as extra OR-join terms — a cheap recall boost that never ANDs (an AND-join would silently empty the result set on uneven corpus coverage).

## Node 2: diagnose_rca

The only node that touches the LLM. Three layers: structured completion, citation validation, fail-safe downgrades.

### Prompt assembly

The system prompt carries the schema contract, the whitelist, and the citation rule — but never the model name (D1) and never an evidence-to-action mapping (the runbooks carry that):

```python
_SYSTEM_PROMPT = (
    "You are the root-cause-analysis engine of a local AI-ops reference "
    "stack. Analyze the incident and answer with a single JSON object that "
    "matches the provided schema exactly.\n"
    "\n"
    "Remediation whitelist — dry_run_action must be one of: flush_cache, "
    "reset_pool, manual_review. Choose manual_review whenever the evidence "
    "does not support a whitelisted action; never propose anything else. "
    "When retrieved chunks corroborate a whitelisted action — the "
    "incident's symptoms match a runbook's documented symptoms and that "
    "runbook prescribes the action — propose that action rather than "
    "deferring to manual_review. Conflicting or insufficient evidence "
    "(e.g., a different failure mode implied by status codes or timeouts) "
    "outranks a runbook match; in that case manual_review remains correct."
    "\n"
    "\n"
    "Citation rule: cite chunk ids from the provided context only; never "
    "invent ids. Every chunk citation must quote the chunk body verbatim."
)
```

The user message is one JSON payload — incident (with `raw_log`, already capped at 8 KB by the schema), correlation summary, and retrieved chunks as nameable `{chunk_id, doc_id, section, body_excerpt}` objects so citations are nameable:

```python
    user_payload = {
        "incident": state.incident.model_dump(mode="json"),
        "correlation": (
            state.correlation.model_dump(mode="json") if state.correlation else None
        ),
        "retrieved_chunks": chunks,
    }
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload)},
    ]
```

### The fail-closed fallback (D7)

Any LLM failure raises `LLMUnavailable` — the wrapper's only exception — and the node constructs the fallback RCA **server-side**, so a hallucinated `fallback: true` can never ride through:

```python
        try:
            out = await llm.complete_structured(LLMRCAOutput, _build_messages(state))
        except LLMUnavailable as exc:
            # D7 fallback contract: constructed SERVER-side — the strict
            # target (LLMRCAOutput) is never involved on this path, so a
            # hallucinated fallback/pre-verified state cannot ride through.
            rca = RCAResult(
                root_cause="llm_unavailable",
                confidence=0.0,
                dry_run_action="manual_review",
                reasoning=(
                    f"structured LLM unavailable ({exc.reason}) — fallback "
                    "RCA, manual review required (D7)"
                ),
                fallback=True,
                fallback_reason=exc.reason,
                evidence_citations=_trace_citations(state),
            )
            degraded = True
        else:
            # from_llm attaches verified=False / fallback=False /
            # fallback_reason=None server-side (D7).
            rca = RCAResult.from_llm(out)
```

The fallback's citations are `_trace_citations(state)` — the trace/request ids the **server** knows, never model-invented. They pass citation validation unchanged (they never verify, never halve).

### Citation validation (D5)

Every chunk citation is checked against the index; each dropped citation drops **and halves** confidence:

```python
        # D5 citation validation — real signature (db, citations,
        # confidence): each dropped chunk citation drops + halves
        # confidence (compounding); trace/log citations pass through.
        cited_chunks_before = sum(
            1 for c in rca.evidence_citations if c.kind == "chunk"
        )
        validation = await validate_citations(db, rca.evidence_citations, rca.confidence)
        rca.evidence_citations = validation.citations
        rca.confidence = validation.confidence
        if validation.dropped:
            log.warning(
                "diagnose_rca: %d citation(s) dropped (confidence halved "
                "per drop): %s",
                len(validation.dropped),
                "; ".join(validation.dropped),
            )
```

The validator itself lives in `rag/index.py` — see [knowledge-base.md](knowledge-base.md#citation-validation).

### The two forced downgrades

**All chunk citations failed** (D8 row 4, enforced here because the gate cannot evaluate it — the validator drops the failed citations, so the gate cannot distinguish "all failed" from "never cited"):

```python
        # D8 row 4, enforced HERE (design node body): all chunk citations
        # failed -> no verified evidence -> manual_review regardless of
        # the proposed action. "All failed" = chunk citations existed and
        # none survived; ZERO citations is not "all failed" — that is D8's
        # fail-safe default row's territory (the gate decides it).
        surviving_chunks = sum(1 for c in validation.citations if c.kind == "chunk")
        if cited_chunks_before > 0 and surviving_chunks == 0:
            log.warning(
                "diagnose_rca: all %d chunk citation(s) failed validation — "
                "forcing manual_review (D8 row 4 via D5 downgrade)",
                cited_chunks_before,
            )
            rca.dry_run_action = "manual_review"
```

**Dry-run payload build failed** — `build_dry_run` runs here, not at execute time, because the gate freezes the payload into `operations.dry_run_json` (NOT NULL): an operation must never exist without its frozen payload:

```python
        dry_run: DryRunPayload | None = None
        if rca.dry_run_action != "manual_review":
            # build_dry_run runs HERE (prepare/low — pure payload
            # construction), not at execute time: policy_gate freezes this
            # payload into operations.dry_run_json (NOT NULL) — an
            # operation must never exist without its frozen payload (D14),
            # and the gate is pure-until-interrupt, so the payload has to
            # be in state before the gate runs.
```

A raise or an `is_error` result from `build_dry_run` forces `manual_review` (plus `degraded = True`) — no payload means no operation, ever.

## The LLM boundary (`llm/client.py`)

`complete_structured` is the only path to the LLM in the entire codebase. One wrapper, one exception type:

```python
class LLMUnavailable(Exception):
    """The wrapper's only exception. reason feeds RCAResult.fallback_reason."""

    def __init__(self, reason: Literal["llm_unavailable", "timeout", "validation_failed"]) -> None:
        self.reason = reason
        super().__init__(reason)
```

### Why there is no `response_format`

The protocol-level structured-output guarantee was **withdrawn**, and the module docstring pins why:

```python
The protocol-level structured-output guarantee (``response_format``
json_schema strict) is WITHDRAWN: the reference serving engine (omlx)
degenerates under constrained decoding on real-size prompts — string fields
come back as ``"..."`` placeholders, or the input payload is echoed back
(2026-12-25 live RCA failures; five-variant replay evidence in
``tmp/repro_llm2.py``, OpenSpec change ``llm-output-boundary``). Withdrawal
ONLY works paired with in-band schema delivery (:func:`_schema_instruction`):
without the constraint, nothing else tells the model the expected shape, and
a captured first attempt came back as a coherent-but-wrong schema (the
incident echoed back) — every call repair-dependent. Do not re-add
``response_format`` or drop the schema message without re-running the
variant matrix (``tmp/repro_llm2.py``) and the two live e2e tests.
```

So the schema rides **in-band** as a prepended system message (`_schema_instruction` serializes `LLMRCAOutput.model_json_schema()`), and Pydantic validation of the extracted JSON is the sole structural guarantee.

### First-complete-object extraction

`_extract_json` takes the first JSON object that decodes whole — non-greedy by construction, which is what eradicated v1's M9 bug (a greedy `re.search(r"\{.*\}")` spanning multiple JSON blocks):

```python
def _extract_json(text: str) -> str:
    """The first COMPLETE, valid JSON object in assistant content.
    ...
    Explicitly NOT v1's greedy ``re.search(r"\\{.*\\}")`` — that regex was
    v1's documented M9 bug (it spans multiple JSON blocks into one
    unparseable mess). ``raw_decode`` is non-greedy by construction.
    """
    cleaned = re.sub(r"```[^\n]*\n?", "", text)  # ```json fences and bare ```
    decoder = json.JSONDecoder()
    i = cleaned.find("{")
    while i != -1:
        try:
            _, end = decoder.raw_decode(cleaned, i)
            return cleaned[i:end]
        except json.JSONDecodeError:
            i = cleaned.find("{", i + 1)
    raise json.JSONDecodeError("no complete JSON object in LLM content", text, 0)
```

### One repair retry

Validation failure feeds the error back and asks once more; exhaustion raises `LLMUnavailable("validation_failed")` with a greppable log line:

```python
        for attempt in range(attempts):
            content = await self._call(url, headers, {**payload_base, "messages": conversation})
            try:
                return schema.model_validate_json(_extract_json(content))
            except (ValidationError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                if attempt + 1 < attempts:
                    # Exactly one repair retry (D7): feed the validation
                    # errors back and ask for the schema shape again.
                    conversation = [
                        *conversation,
                        {"role": "assistant", "content": content},
                        {
                            "role": "user",
                            "content": (
                                f"Previous output failed validation: {last_error}. "
                                "Respond with JSON matching the schema exactly."
                            ),
                        },
                    ]
                    continue
```

The transport layer (`_call`) is the only code that touches the HTTP response: every failure mode — timeout, connect error, malformed body, empty `choices`, non-dict elements, empty content — maps to `LLMUnavailable` with a named reason and a log line. Never-5xx is structural here, not aspirational.

### Why the strict target excludes server-owned fields

`LLMRCAOutput` is the parse target; `RCAResult` is what the graph carries. The split is deliberate (`graph/state.py`):

```python
class LLMRCAOutput(BaseModel):
    """Strict Pydantic parse target — the LLM must produce exactly this shape
    (D7; the protocol-level json_schema guarantee is withdrawn, see
    llm/client.py — Pydantic validation is the sole structural guarantee).
    Server-owned fields are ABSENT by design: ``verified`` (citation
    validation, D5), ``fallback``, ``fallback_reason`` (degraded state). The
    complete shape forces the model to fill every property — it cannot
    honestly produce those, so it fabricates them, and a hallucinated
    ``fallback: true`` or ``verified: true`` would ride through untouched.
    RCAResult.from_llm attaches them server-side."""
```

The complete-shape trick matters: if `fallback` existed on the target, a model *could* honestly produce it; absent, it fabricates. `from_llm` is the one place server truth attaches:

```python
    @classmethod
    def from_llm(cls, out: LLMRCAOutput) -> "RCAResult":
        """Server attaches what the LLM cannot know: verified=False on every
        chunk citation (validate_citations flips only the ones that pass D5),
        fallback=False, fallback_reason=None. The fields do not exist on the
        strict target, so a model cannot inject a degraded or pre-verified
        state."""
```

`LLMRCAOutput` also carries two degenerate-output guards: `max_length=2000` on `root_cause`/`reasoning` (a runaway string fails validation instead of riding through) and a field validator rejecting `""`/whitespace/`"..."` placeholders — the serving engine's constrained-decoding failure signature:

```python
    @field_validator("root_cause", "reasoning")
    @classmethod
    def _reject_placeholder_content(cls, value: str) -> str:
        """Degenerate-output guard (llm-output-boundary D2): empty,
        whitespace-only, and the literal ``"..."`` placeholder can never be
        legitimate RCA content — they are the serving engine's constrained-
        decoding failure signature, and the pydantic schema validates SHAPE
        only, so without this guard a placeholder rides through as a
        "valid" RCA. ..."""
        if value.strip() in ("", "..."):
            raise ValueError("placeholder RCA content — not evidence")
        return value
```

## Nodes 3-5 in brief

The remaining three nodes are covered in depth elsewhere:

| Node | What it does | Doc |
|---|---|---|
| `policy_gate` | Pure `decide_policy` call, then the D14 writes (operation + approval rows), the best-effort openwindow ingest push, and `interrupt()` on `APPROVAL_REQUIRED` | [policy-gate.md](policy-gate.md), [hitl-and-execution.md](hitl-and-execution.md) |
| `execute_remediation` | One MCP tool invocation (`execute_remediation`), server-side approval check, frozen-payload execution, attempt row; success flips the openwindow incident to `EXECUTED` | [hitl-and-execution.md](hitl-and-execution.md) |
| `finalize` | `compute_roi` + checked write-back to openwindow | [observability.md](observability.md) |

`finalize` is short enough to show whole (`graph/nodes.py`):

```python
    async def finalize(state: GraphState) -> dict[str, Any]:
        roi = await compute_roi(db, state)
        if state.incident_id is None:
            # ingest failed -> no incident to key on
            roi.writeback_status = "not_attempted"
        else:
            # keyed by incident id — POST /api/v1/incidents/{id}/roi
            # (D10: status-checked, one retry; v1 keyed by fingerprint
            # nowhere — the mounted route takes the id).
            ok = await write_back_roi(
                http,
                openwindow_url=settings.OPENWINDOW_URL,
                incident_id=state.incident_id,
                roi=roi,
            )
            roi.writeback_status = "ok" if ok else "failed"
        return {"roi": roi.model_dump(mode="json")}
```

## Degradation matrix

No dependency failure ever fails the analysis — every fault maps to a documented degradation. The `degraded` flag rides state and surfaces in the response and `/health`.

| Fault | Node | Behavior |
|---|---|---|
| Incident history unavailable | correlate_and_retrieve | Empty history, `degraded = True`; correlation still computed from the current incident |
| LLM down / timeout / invalid output | diagnose_rca | Server-built fallback RCA (`root_cause="llm_unavailable"`, confidence 0.0, `manual_review`), `degraded = True` |
| Chunk citation hallucinated | diagnose_rca | Citation dropped, confidence halved (compounding), warning logged |
| All chunk citations failed | diagnose_rca | Action forced to `manual_review` (D8 row 4, upstream of the gate) |
| `build_dry_run` failed or raised | diagnose_rca | Action forced to `manual_review`, `degraded = True` |
| openwindow ingest unreachable / non-201 | policy_gate | `incident_id` stays `None`; warning logged; the gate's own decision is unaffected |
| Execute tool raised or returned `is_error` | execute_remediation | `degraded = True`; lifecycle outcome via the operation row — never a blind retry, never an exception through the graph |
| openwindow status write failed | execute_remediation | Warning only; the operation record remains the outcome of record |
| ROI write-back failed | finalize | `writeback_status = "failed"` (or `"not_attempted"` with no incident id) |

The single exception to "never fails": the preflight checks at startup (D1) refuse to serve if the LLM is unreachable or the store cannot open — fail fast before traffic, not per request.

## Where to learn more

| Topic | Doc |
|---|---|
| The decision table + gate mechanics | [policy-gate.md](policy-gate.md) |
| Index build, retrieval, citation validation | [knowledge-base.md](knowledge-base.md) |
| Approvals, execution lifecycle, reconciliation | [hitl-and-execution.md](hitl-and-execution.md) |
| End-to-end walkthrough with a real incident | [incident-lifecycle.md](../guide/incident-lifecycle.md) |
| HTTP surface around the graph | [aiops-sentinel.md](../services/aiops-sentinel.md) |
| ROI math | [observability.md](observability.md) |
| Design rationale (D3-D8) | [architecture.md](../dev/architecture.md) |