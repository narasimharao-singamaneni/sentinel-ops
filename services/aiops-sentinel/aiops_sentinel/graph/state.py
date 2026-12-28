"""Graph state + API Pydantic schemas (design Data Structures — Task 5.1).

Every schema below is the design's Data Structures block, verbatim — this
module is the SINGLE source. Two families live here and never mix:

- **State schemas** ride the graph's typed state (:class:`GraphState`) and
  the checkpoint payload; they are validated on resume (D2). The strict
  LLM target (:class:`LLMRCAOutput`) is separate from the server-side
  :class:`RCAResult` on purpose — the strict schema forces the model to
  fill every property, so server-owned fields (``verified``, ``fallback``,
  ``fallback_reason``) are ABSENT from it by design; a hallucinated
  ``fallback: true`` would ride through untouched otherwise.
  :meth:`RCAResult.from_llm` attaches them server-side.
- **API schemas** (``AnalyzeRequest`` ... ``ExecutionRead``) are HTTP
  surface types — separate types throughout, never reused across the
  state/API boundary (pinned by test_state).

``tools/models.py`` re-exports the two overlapping tool models
(:class:`RetrievedChunk`, :class:`DryRunPayload`) from here — one
definition, no second source of truth (the consolidation Task 5.1 owns).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------------------
# Graph state schemas
# ---------------------------------------------------------------------------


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
    fingerprint: str  # sha256(service|signature|endpoint)[:16]


class Correlation(BaseModel):
    window_events: int
    distinct_error_signatures: int  # REAL values — M9 fix
    distinct_services: int  # REAL values — M9 fix
    related_incident_fps: list[str] = []


class RetrievedChunk(BaseModel):
    chunk_id: str
    doc_id: str
    section: str
    body_excerpt: str  # first 240 chars, for prompt + display
    score: float  # normalized 0..1 (bm25-derived)
    source_kind: Literal["runbook", "chaos_signature", "incident_resolution"]
    meta: dict[str, Any] = {}


class LLMCitation(BaseModel):
    """Strict json_schema target for a citation — exactly what the LLM can
    know. The LLM cites retrieved chunks only (the prompt carries chunk ids
    + body excerpts); trace/log citations are server-side. diagnose_rca maps
    each to Citation(kind="chunk", ..., verified=False)."""

    ref: str  # chunk_id of a retrieved chunk
    quote: str  # verbatim substring of the chunk body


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

    # max_length is a SHAPE constraint (same mechanism as ``reasoning``
    # below), not a content heuristic: it is the guard against the observed
    # schema-valid repetition-loop degeneracy (review M1) — a runaway
    # root_cause fails validation and triggers the repair retry instead of
    # riding through as a "valid" RCA.
    root_cause: str = Field(max_length=2000)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_citations: list[LLMCitation] = []
    dry_run_action: Literal["flush_cache", "reset_pool", "manual_review"]
    reasoning: str = Field(max_length=2000)
    roi_inputs: dict[str, float] = {}  # e.g. {"est_manual_minutes": 90}

    @field_validator("root_cause", "reasoning")
    @classmethod
    def _reject_placeholder_content(cls, value: str) -> str:
        """Degenerate-output guard (llm-output-boundary D2): empty,
        whitespace-only, and the literal ``"..."`` placeholder can never be
        legitimate RCA content — they are the serving engine's constrained-
        decoding failure signature, and the pydantic schema validates SHAPE
        only, so without this guard a placeholder rides through as a
        "valid" RCA. Deliberately narrow: no length or content heuristics
        (a short real RCA is legitimate; a sentence containing dots passes —
        only the exact placeholder forms are rejected). Because the guard
        lives on the parse target it wires into the client's existing
        repair-retry automatically: a degenerate first response fails
        validation, the retry fires, and a second degenerate response
        raises LLMUnavailable("validation_failed") -> the D7 fail-closed
        fallback. Placeholder output can never become an RCA."""
        if value.strip() in ("", "..."):
            raise ValueError("placeholder RCA content — not evidence")
        return value


class Citation(BaseModel):
    kind: Literal["trace", "chunk", "log"]
    ref: str  # trace_id | chunk_id | log line ref
    quote: str | None = None  # required kind=="chunk": substring of chunk body
    verified: bool = False  # set by citation validation (D5), never by the LLM


class RCAResult(BaseModel):
    """Server-side RCA model: LLMRCAOutput's fields plus server-attached
    ones. Built via from_llm(out) after complete_structured, or constructed
    directly on the fallback path. NOT a json_schema target — that is
    LLMRCAOutput."""

    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_citations: list[Citation] = []
    dry_run_action: Literal["flush_cache", "reset_pool", "manual_review"]
    reasoning: str = Field(max_length=2000)
    roi_inputs: dict[str, float] = {}  # e.g. {"est_manual_minutes": 90}
    fallback: bool = False  # server-attached — the LLM never sets it
    fallback_reason: (
        Literal["llm_unavailable", "timeout", "validation_failed"] | None
    ) = None

    @classmethod
    def from_llm(cls, out: LLMRCAOutput) -> "RCAResult":
        """Server attaches what the LLM cannot know: verified=False on every
        chunk citation (validate_citations flips only the ones that pass D5),
        fallback=False, fallback_reason=None. The fields do not exist on the
        strict target, so a model cannot inject a degraded or pre-verified
        state."""
        return cls(
            root_cause=out.root_cause,
            confidence=out.confidence,
            evidence_citations=[
                Citation(
                    kind="chunk", ref=c.ref, quote=c.quote, verified=False
                )
                for c in out.evidence_citations
            ],
            dry_run_action=out.dry_run_action,
            reasoning=out.reasoning,
            roi_inputs=out.roi_inputs,
            fallback=False,
            fallback_reason=None,
        )


class PolicyDecision(BaseModel):
    mode: Literal["AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW"]
    risk_class: Literal["low", "high"] | None = None
    reasons: list[str] = []


class ApprovalInterruptPayload(BaseModel):
    """What interrupt() surfaces to the API/openwindow."""

    thread_id: str
    operation_id: str  # D14 — the operation this approval authorizes
    incident_fp: str
    service: str
    action: str
    target: str
    risk_class: str
    confidence: float
    rca_summary: str  # root_cause + reasoning excerpt
    citations: list[Citation]
    dry_run: dict[str, Any]
    expires_at: datetime


class ApprovalDecision(BaseModel):
    """The resume value — validated pre-commit via
    interrupt(response_schema=...) (D2/D4)."""

    approved: bool
    approved_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)


class DryRunPayload(BaseModel):
    action: str
    target: str
    preview: dict[str, Any]  # what would change; JSON-serializable
    reversible: bool
    approval_id: str | None = None  # thread_id of the authorizing row


class OperationRecord(BaseModel):
    """Durable record of one decided remediation (D14). The
    action-definition fields are immutable — written once at policy_gate;
    only status/reconcile fields change."""

    operation_id: str  # op-{uuid4hex} — stable across retries/restarts
    idempotency_key: str  # UNIQUE; defaults to operation_id
    thread_id: str
    incident_fp: str
    service: str
    action: str
    target: str
    risk_class: Literal["low", "high"]
    dry_run: DryRunPayload  # frozen at decision time
    model: str
    approval_ref: str  # approval_requests.thread_id that authorizes
    evidence: dict[str, Any] = {}  # citations + trace/request ids at decision time
    status: Literal[
        "PENDING",
        "EXECUTING",
        "SUCCEEDED",
        "FAILED",
        "UNKNOWN",
        "REJECTED",
        "EXPIRED",
        "ACKNOWLEDGED",
    ]
    trace_id: str | None = None
    created_at: datetime
    decided_at: datetime | None = None
    settled_at: datetime | None = None
    reconcile: dict[str, Any] | None = None
    reconciled_at: datetime | None = None


class ExecutionRecord(BaseModel):
    """One handler invocation (D14) — the row /api/v1/executions reads.
    v1's field set is preserved; the operation linkage is additive.
    Decision-level outcomes (REJECTED/EXPIRED) live on OperationRecord,
    never here."""

    execution_id: str  # att-{uuid4hex}
    operation_id: str  # additive (D14)
    attempt_no: int  # additive (D14) — 1-based per operation
    thread_id: str
    incident_fp: str
    action: str
    target: str
    mode: Literal["auto", "approved"]
    status: Literal["STARTED", "SUCCEEDED", "FAILED", "UNKNOWN"]
    dry_run: DryRunPayload | None = None
    result: dict[str, Any] | None = None
    model: str
    trace_id: str | None = None  # per-attempt
    request_id: str | None = None  # additive (D14) — per-attempt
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
    # approval-expiry-settlement D4 — the lifecycle outcome the report
    # tells, derived at finalize from the state the graph already carries.
    # Additive with an executed default (the D4 legacy rule: rows without
    # an outcome are treated as executed); compute_roi always sets it
    # explicitly, so the default is the compatibility floor, never a
    # silent guess. Non-executed outcomes suppress the savings HEADLINE at
    # presentation (D5) — the numbers above keep their formulas.
    outcome: Literal["executed", "rejected", "expired", "manual_review", "not_executed"] = "executed"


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


# ---------------------------------------------------------------------------
# API schemas — separate types from the state schemas above, never reused
# (full definitions here; Interfaces keeps only endpoint prose).
# ---------------------------------------------------------------------------


class AnalyzeRequest(BaseModel):
    """POST /api/v1/analyze request — the EXACT field set
    person-api's SentinelErrorReporterMiddleware posts
    (services/person-api/app/error_reporter.py _build_event, verified
    against source). All fields optional: v1's normalizer tolerated missing
    keys (defaults, synthetic trace ids) and v2 keeps that tolerance. The
    compatibility contract is the field set, asserted in test_api_contract
    against the reporter's test fixture. correlate derives
    IncidentEvent.endpoint / .error_signature / .error_type from these
    fields (path -> endpoint; exception name in error_detail -> signature)
    — the state model's richer shape is derived, never posted."""

    service: str = "person-api"
    method: str | None = None  # e.g. "GET"
    path: str | None = None  # e.g. "/api/v1/workers"
    status_code: int | None = None
    timestamp: str | None = None  # ISO-8601; malformed -> 400 (v1 behavior)
    request_id: str | None = None
    trace_id: str | None = None  # absent/blank -> synthetic trace (v1)
    span_id: str | None = None  # v2 carries it; span retrieval deferred (D13)
    error_detail: str | None = None  # "TimeoutError: ..." — signature source


# v1 also accepted raw log TEXT bodies (a curl convenience with no
# production consumer — the reporter always posts JSON). v2 is JSON-only:
# an acceptance narrowing, not a contract change for the reporter.


class ApprovalSummary(BaseModel):
    required: bool
    expires_at: datetime | None = None


class AnalyzeResponse(BaseModel):
    """POST /api/v1/analyze response. v1's envelope ({incident_id,
    ingested, duplicate, rca: {...}, roi}) is REPLACED, not preserved —
    the only consumer is person-api's fire-and-forget reporter, which logs
    the status code and never parses the body (verified: error_reporter.py
    reads resp.status_code only); ingest state is observable out-of-band
    (openwindow incidents + the operations endpoint). v1's incident_id is
    kept as an additive field because it is the correlation handle certify
    and the dashboard cite."""

    analysis_id: str  # = thread_id (incident-...)
    incident_id: str | None = None  # v1 field kept: openwindow incident id
    #   (null when ingest failed)
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = ""  # RCAResult.reasoning; "" on fallback
    citations: list[Citation]  # verified flags set by D5 validation
    recommended_action: str  # dry_run_action
    dry_run: DryRunPayload | None = None  # built at diagnose_rca iff action
    #   != manual_review (null only for MANUAL_REVIEW); frozen into the
    #   operation at the gate (D14)
    policy_mode: Literal["AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW"]
    approval: ApprovalSummary | None = None  # non-null iff APPROVAL_REQUIRED
    execution: ExecutionRecord | None = None  # non-null iff AUTO (inline)
    fallback: bool = False
    fallback_reason: (
        Literal["llm_unavailable", "timeout", "validation_failed"] | None
    ) = None
    roi: RoiReport
    degraded: bool = False  # any fallback engaged


class ExecuteRequest(BaseModel):
    """POST /api/v1/execute request — replaces v1's
    {incident_id, dry_run_payload}."""

    thread_id: str = Field(min_length=1)
    approved: bool
    approved_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)


class ExecuteResponse(BaseModel):
    """Lifecycle outcome — always 200 for valid requests (never-5xx)."""

    status: Literal[
        "EXECUTED", "REJECTED", "EXPIRED", "ALREADY_DECIDED", "NOT_FOUND",
        "IN_PROGRESS",
    ]
    operation_id: str | None = None  # additive (D14)
    operation_status: Literal[
        "PENDING", "EXECUTING", "SUCCEEDED", "FAILED", "UNKNOWN", "REJECTED",
        "EXPIRED", "ACKNOWLEDGED",
    ] | None = None
    execution: ExecutionRecord | None = None
    detail: str = ""


class ApprovalItem(BaseModel):
    """GET /api/v1/approvals item — what the dashboard's approval queue
    renders."""

    thread_id: str
    service: str
    action: str
    risk_class: Literal["low", "high"]
    confidence: float  # post-D5 halving, 0..1
    rca_summary: str  # root_cause + reasoning excerpt, capped
    citations: list[Citation]
    dry_run: DryRunPayload
    runbook_risk_hint: (
        str | None
    ) = None  # runbook frontmatter risk_class — shown to the approver,
    #   never a routing input (D8)
    expires_at: datetime
    created_at: datetime
    # additive (review round 2026-12-04): terminal-decision fields the
    # decision-history view renders — the PENDING queue ignores them
    status: Literal[
        "PENDING", "APPROVED", "REJECTED", "EXPIRED", "ACKNOWLEDGED",
        "AUTO_APPROVED",
    ] = "PENDING"
    decided_at: datetime | None = None
    approved_by: str | None = None
    note: str | None = None


class ExecutionRead(BaseModel):
    """GET /api/v1/executions row — v1's field set FROZEN (certify
    contract) + additive fields. v1 rows were {incident_id, status:
    "executed", timestamp, dry_run: true} (v1 never really executed;
    dry_run was always true). v2 maps: incident_id <- attempt.incident_fp;
    timestamp <- started_at; dry_run=false (v2 executes for real); status
    carries attempt-level values. The frozen contract is the FIELD SET, not
    the values — asserted in test_api_contract."""

    # v1 fields (frozen)
    incident_id: str
    status: str  # STARTED | SUCCEEDED | FAILED | UNKNOWN
    timestamp: str
    dry_run: bool = False
    # additive (v2 + D14)
    execution_id: str
    thread_id: str
    mode: Literal["auto", "approved"]
    model: str
    trace_id: str | None = None
    operation_id: str  # D14
    attempt_no: int  # D14
    request_id: str | None = None  # D14
    action: str
    target: str
    duration_ms: int | None = None


class OperationListItem(OperationRecord):
    """GET /api/v1/operations row — OperationRecord's field set plus the
    attempt summary the design's list contract carries ("OperationRecord[]
    with attempt summaries"; the dashboard's execution history renders
    attempt count + mode). ``mode`` is the AUTHORIZING approval row's mode
    ('auto'|'approval' — the approval_requests column vocabulary, joined
    via approval_ref); None only if the approval row is somehow absent.
    ``attempt_count`` counts every attempt row of the operation (0 for a
    PENDING/REJECTED/EXPIRED decision that never invoked the handler)."""

    attempt_count: int = 0
    mode: Literal["auto", "approval"] | None = None


class AcknowledgeRequest(BaseModel):
    """POST /api/v1/approvals/{thread_id}/acknowledge request
    (review round F3)."""

    acknowledged_by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)


class AcknowledgeResponse(BaseModel):
    """Lifecycle outcome — always 200 for valid requests; never resumes
    the graph."""

    status: Literal["ACKNOWLEDGED", "NOT_FOUND", "ALREADY_DECIDED", "EXPIRED"]
    detail: str = ""