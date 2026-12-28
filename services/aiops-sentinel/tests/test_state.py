"""Task 5.1 — graph/state.py schema pins.

The design's Data Structures block (design.md 752+) is the single source;
these tests pin the properties the schemas must honor: the strict LLM
target cannot express server-owned fields (D7), ``RCAResult.from_llm``
attaches them server-side, the state/API families never double for each
other (Task 5.1's -v), and the consolidated tool models are re-exported
from here — one definition, no second source of truth.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal, get_args, get_origin

import pytest
from pydantic import ValidationError

from aiops_sentinel.graph import state as st
from aiops_sentinel.graph.state import (
    AcknowledgeRequest,
    AcknowledgeResponse,
    ApprovalDecision,
    ApprovalInterruptPayload,
    ApprovalItem,
    ApprovalSummary,
    AnalyzeRequest,
    AnalyzeResponse,
    Citation,
    Correlation,
    DryRunPayload,
    ExecuteRequest,
    ExecuteResponse,
    ExecutionRead,
    ExecutionRecord,
    GraphState,
    IncidentEvent,
    LLMCitation,
    LLMRCAOutput,
    OperationRecord,
    PolicyDecision,
    RetrievedChunk,
    RoiReport,
    RCAResult,
)

# The two schema families (design Data Structures). API envelopes nest
# state schemas freely (AnalyzeResponse.citations: list[Citation],
# ExecuteResponse.execution: ExecutionRecord) — the pin is that the
# ENVELOPE types are separate, and the strict LLM family never crosses
# HTTP at all.
STATE_SCHEMAS = [
    IncidentEvent,
    Correlation,
    RetrievedChunk,
    LLMCitation,
    LLMRCAOutput,
    Citation,
    RCAResult,
    PolicyDecision,
    ApprovalInterruptPayload,
    ApprovalDecision,
    DryRunPayload,
    OperationRecord,
    ExecutionRecord,
    RoiReport,
    GraphState,
]
API_SCHEMAS = [
    AnalyzeRequest,
    ApprovalSummary,
    AnalyzeResponse,
    ExecuteRequest,
    ExecuteResponse,
    ApprovalItem,
    ExecutionRead,
    AcknowledgeRequest,
    AcknowledgeResponse,
]
LLM_ONLY_SCHEMAS = {LLMRCAOutput, LLMCitation}


def _literal_values(model, field: str) -> set:
    """Every value a Literal field can carry — flattening Optional unions
    (``Literal[...] | None`` yields ``(Literal[...], NoneType)``, not the
    inner values) and normalizing NoneType to None."""

    def _collect(annotation) -> set:
        if get_origin(annotation) is Literal:
            return set(get_args(annotation))
        if annotation is None or annotation is type(None):
            return {None}
        args = get_args(annotation)
        if not args:
            return {annotation}
        found: set = set()
        for arg in args:
            found |= _collect(arg)
        return found

    return _collect(model.model_fields[field].annotation)


def _annotation_types(annotation) -> set:
    """Every class reachable in a (possibly generic) annotation."""
    found: set = set()
    if get_origin(annotation) is not None:
        for arg in get_args(annotation):
            found |= _annotation_types(arg)
    elif isinstance(annotation, type):
        found.add(annotation)
    return found


# ---------------------------------------------------------------------------
# The strict LLM target (D7) — server-owned fields are structurally absent
# ---------------------------------------------------------------------------


def test_llm_target_cannot_express_server_fields():
    """The strict Pydantic target forces a complete shape — the model cannot
    honestly produce ``verified``/``fallback``/``fallback_reason``, so those
    fields are ABSENT from LLMRCAOutput/LLMCitation by design (the
    protocol-level json_schema guarantee is withdrawn — llm/client.py owns
    the parse path now). A hallucinated ``fallback: true`` or ``verified:
    true`` would ride through untouched otherwise (D7)."""
    llm_fields = set(LLMRCAOutput.model_fields)
    assert not {"fallback", "fallback_reason", "verified"} & llm_fields
    assert set(LLMCitation.model_fields) == {"ref", "quote"}
    # The server-side model DOES carry them.
    rca_fields = set(RCAResult.model_fields)
    assert {"fallback", "fallback_reason"} <= rca_fields
    assert "verified" in set(Citation.model_fields)


# ---------------------------------------------------------------------------
# Placeholder guards (llm-output-boundary D2) — degenerate output can never
# ride through as a valid RCA; the repair retry fires instead
# ---------------------------------------------------------------------------


def _llm_output(**overrides):
    fields = {
        "root_cause": "pool exhaustion",
        "confidence": 0.8,
        "evidence_citations": [],
        "dry_run_action": "reset_pool",
        "reasoning": "the 503 wall matches the runbook",
    }
    fields.update(overrides)
    return LLMRCAOutput(**fields)


@pytest.mark.parametrize("placeholder", ["...", "", "   ", "\n\t "])
def test_llm_target_rejects_placeholder_root_cause(placeholder):
    """The observed omlx degeneracy signature — empty/whitespace/literal
    "..." — fails validation on root_cause (no length or content
    heuristics: only the exact placeholder forms)."""
    with pytest.raises(ValidationError):
        _llm_output(root_cause=placeholder)


@pytest.mark.parametrize("placeholder", ["...", "", "   ", "\n\t "])
def test_llm_target_rejects_placeholder_reasoning(placeholder):
    with pytest.raises(ValidationError):
        _llm_output(reasoning=placeholder)


def test_llm_target_accepts_short_but_real_content():
    """A short real RCA is legitimate — the guard rejects placeholder
    FORMS, never brevity."""
    out = _llm_output(root_cause="pool exhausted", reasoning="503 wall")
    assert out.root_cause == "pool exhausted"


def test_llm_target_accepts_sentences_containing_dots():
    """Only the EXACT literal "..." (after strip) is rejected — ellipsis
    inside a real sentence passes."""
    out = _llm_output(
        root_cause="Pool exhaustion... likely limiter saturation.",
        reasoning="The limiter rejected requests. Confidence is high.",
    )
    assert out.root_cause.startswith("Pool exhaustion...")


def test_llm_target_rejects_repetition_loop_root_cause():
    """Review M1: the observed e2e degeneracy was a SCHEMA-VALID repetition
    loop in root_cause ("database query timeout ... — " x20) that sailed
    through the placeholder guard. The max_length shape cap (same mechanism
    reasoning always had) makes a runaway fail validation — the repair
    retry fires instead of it riding through as a "valid" RCA to the
    dashboard and the approval queue."""
    loop = "database query timeout on pg_sleep (1107f1fb) — " * 200
    assert len(loop) > 2000
    with pytest.raises(ValidationError):
        _llm_output(root_cause=loop)


def test_llm_target_accepts_root_cause_at_the_cap():
    """The cap is a shape constraint, not a content judgment: a real 2000-char
    RCA passes; 2001 chars fails."""
    assert len(_llm_output(root_cause="x" * 2000).root_cause) == 2000
    with pytest.raises(ValidationError):
        _llm_output(root_cause="x" * 2001)


def test_from_llm_attaches_server_side_fields():
    out = LLMRCAOutput(
        root_cause="cache exhaustion",
        confidence=0.9,
        evidence_citations=[LLMCitation(ref="c1", quote="flush the cache")],
        dry_run_action="flush_cache",
        reasoning="signature matches runbook section 2",
        roi_inputs={"est_manual_minutes": 90},
    )
    result = RCAResult.from_llm(out)
    assert result.fallback is False
    assert result.fallback_reason is None
    assert len(result.evidence_citations) == 1
    citation = result.evidence_citations[0]
    assert citation.kind == "chunk"
    # Citation validation (D5) flips verified — from_llm never pre-verifies.
    assert citation.verified is False
    assert result.root_cause == out.root_cause
    assert result.roi_inputs == {"est_manual_minutes": 90}


def test_rcaresult_confidence_is_bounded():
    with pytest.raises(ValidationError):
        RCAResult(
            root_cause="x", confidence=1.5, dry_run_action="manual_review",
            reasoning="r",
        )
    with pytest.raises(ValidationError):
        LLMRCAOutput(
            root_cause="x", confidence=-0.1, dry_run_action="manual_review",
            reasoning="r",
        )


def test_approval_decision_validates_the_resume_value():
    """The resume value is validated pre-commit via
    interrupt(response_schema=ApprovalDecision) (D2/D4) — an invalid resume
    leaves the interrupt pending."""
    with pytest.raises(ValidationError):
        ApprovalDecision(approved=True, approved_by="")
    with pytest.raises(ValidationError):
        ApprovalDecision(approved=True, approved_by="x" * 101)
    with pytest.raises(ValidationError):
        ApprovalDecision(approved=True, approved_by="x", note="n" * 1001)
    ok = ApprovalDecision(approved=True, approved_by="dashboard", note=None)
    assert ok.model_dump() == {
        "approved": True, "approved_by": "dashboard", "note": None,
    }


# ---------------------------------------------------------------------------
# Task 5.1's -v: state schemas never double as API schemas
# ---------------------------------------------------------------------------


def test_state_and_api_envelopes_are_disjoint_types():
    """No schema is both a state schema and an API envelope, and neither
    family subclasses the other — the two families are separate types
    throughout (Task 5.1's -v)."""
    for s in STATE_SCHEMAS:
        for a in API_SCHEMAS:
            assert s is not a, f"{s.__name__} doubles as {a.__name__}"
            assert not issubclass(s, a) and not issubclass(a, s)
    # GraphState itself is never an HTTP surface type.
    assert GraphState not in API_SCHEMAS


def test_strict_llm_family_never_crosses_http():
    """LLMRCAOutput/LLMCitation appear in no API schema's field annotations
    (recursively) — the model-facing surface stays behind the server; only
    server-side RCAResult/Citation ride the wire."""
    for api in API_SCHEMAS:
        for field_name, field in api.model_fields.items():
            found = _annotation_types(field.annotation)
            leaked = found & LLM_ONLY_SCHEMAS
            assert not leaked, (
                f"{api.__name__}.{field_name} exposes LLM-only schema(s): "
                f"{sorted(c.__name__ for c in leaked)}"
            )


def test_all_schemas_live_in_graph_state_module():
    """One definition, one module — the consolidation Task 5.1 owns."""
    for schema in STATE_SCHEMAS + API_SCHEMAS:
        assert schema.__module__ == "aiops_sentinel.graph.state"


def test_tools_models_reexport_from_the_single_source():
    """tools/models.py re-exports the two consolidated schemas — identity,
    not copies (a second definition would drift)."""
    from aiops_sentinel.tools import models as tm

    assert tm.RetrievedChunk is st.RetrievedChunk
    assert tm.DryRunPayload is st.DryRunPayload
    # The wrapper page validates state-family chunks.
    page = tm.RetrievedChunkPage(
        chunks=[
            RetrievedChunk(
                chunk_id="c1", doc_id="d1", section="s", body_excerpt="b",
                score=0.5, source_kind="runbook",
            )
        ]
    )
    assert page.chunks[0].chunk_id == "c1"


# ---------------------------------------------------------------------------
# API contract shape pins (the endpoints land at 5.4 — shapes are frozen now)
# ---------------------------------------------------------------------------


def test_analyze_request_tolerates_missing_keys():
    """v1's normalizer tolerated missing keys and v2 keeps that tolerance —
    every field optional; the reporter's full payload always validates."""
    bare = AnalyzeRequest()
    assert bare.service == "person-api"
    full = AnalyzeRequest(
        service="person-api", method="GET", path="/api/v1/workers",
        status_code=503, timestamp="2026-12-04T12:00:00+00:00",
        request_id="req-42", trace_id="abc123", span_id="span-7",
        error_detail="TimeoutError: connection pool exhausted after 5s",
    )
    assert full.status_code == 503


def test_analyze_response_is_flat_with_fallback():
    """The frozen v2 contract: flat AnalyzeResponse with fallback_reason —
    v1's nested envelope ({incident_id, ingested, duplicate, rca, roi}) is
    REPLACED."""
    fields = set(AnalyzeResponse.model_fields)
    assert {"analysis_id", "root_cause", "confidence", "reasoning",
            "citations", "recommended_action", "dry_run", "policy_mode",
            "approval", "execution", "fallback", "fallback_reason",
            "roi", "degraded", "incident_id"} <= fields
    assert _literal_values(AnalyzeResponse, "policy_mode") == {
        "AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW",
    }
    assert _literal_values(AnalyzeResponse, "fallback_reason") == {
        "llm_unavailable", "timeout", "validation_failed", None,
    }


def test_execute_response_outcome_vocabulary():
    """The six lifecycle outcomes, always 200 for valid requests."""
    assert _literal_values(ExecuteResponse, "status") == {
        "EXECUTED", "REJECTED", "EXPIRED", "ALREADY_DECIDED", "NOT_FOUND",
        "IN_PROGRESS",
    }
    assert set(ExecuteRequest.model_fields) == {
        "thread_id", "approved", "approved_by", "note",
    }


def test_acknowledge_response_vocabulary():
    assert _literal_values(AcknowledgeResponse, "status") == {
        "ACKNOWLEDGED", "NOT_FOUND", "ALREADY_DECIDED", "EXPIRED",
    }
    assert set(AcknowledgeRequest.model_fields) == {
        "acknowledged_by", "note",
    }


def test_execution_read_frozen_v1_field_set_plus_additive():
    """v1's field set FROZEN (certify contract) + the additive fields —
    the frozen contract is the FIELD SET, asserted against live endpoints
    at 5.4; the shape is pinned here."""
    fields = set(ExecutionRead.model_fields)
    v1_frozen = {"incident_id", "status", "timestamp", "dry_run"}
    additive = {
        "execution_id", "thread_id", "mode", "model", "trace_id",
        "operation_id", "attempt_no", "request_id", "action", "target",
        "duration_ms",
    }
    assert v1_frozen <= fields
    assert additive <= fields


def test_operation_and_execution_status_vocabularies():
    assert _literal_values(OperationRecord, "status") == {
        "PENDING", "EXECUTING", "SUCCEEDED", "FAILED", "UNKNOWN",
        "REJECTED", "EXPIRED", "ACKNOWLEDGED",
    }
    assert _literal_values(ExecutionRecord, "status") == {
        "STARTED", "SUCCEEDED", "FAILED", "UNKNOWN",
    }
    assert _literal_values(ExecutionRecord, "mode") == {"auto", "approved"}


def test_policy_decision_fail_safe_vocabulary():
    assert _literal_values(PolicyDecision, "mode") == {
        "AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW",
    }


def test_graph_state_defaults_and_required_thread_id():
    """D4 rule 2: thread_id is required (the /analyze handler sets it;
    nodes reach it without a RunnableConfig). Everything else defaults."""
    incident = IncidentEvent(
        service="person-api", endpoint="/api/v1/workers",
        error_signature="TimeoutError", timestamp="2026-12-04T12:00:00Z",
        fingerprint="f" * 16,
    )
    with pytest.raises(ValidationError):
        GraphState()  # thread_id + incident required
    state = GraphState(thread_id="incident-" + "f" * 16 + "-" + "a1b2c3d4",
                       incident=incident)
    assert state.correlation is None
    assert state.retrieved_chunks == []
    assert state.operation_id is None
    assert state.dry_run is None
    assert state.execution is None
    assert state.degraded is False


def test_graph_state_received_at_defaults_to_clock():
    """v3 D1: the safety-net default — a GraphState built WITHOUT an
    explicit stamp gets the construction clock (aware UTC, within the
    request window), so compute_roi never receives None. The analyze
    entry points stamp explicitly; this is the net under a future entry
    point that forgets (construction time ≈ request time — honest)."""
    before = datetime.now(timezone.utc)
    incident = IncidentEvent(
        service="person-api", endpoint="/api/v1/workers",
        error_signature="TimeoutError", timestamp="2026-12-04T12:00:00Z",
        fingerprint="f" * 16,
    )
    state = GraphState(thread_id="incident-" + "f" * 16 + "-" + "a1b2c3d4",
                       incident=incident)
    after = datetime.now(timezone.utc)
    assert state.received_at is not None
    assert state.received_at.tzinfo is not None  # aware — compute_roi floors naive
    assert before - timedelta(seconds=5) <= state.received_at <= after + timedelta(seconds=5)


def test_incident_event_raw_log_capped():
    incident = {
        "service": "person-api", "error_signature": "s",
        "timestamp": "2026-12-04T12:00:00Z", "fingerprint": "f" * 16,
    }
    with pytest.raises(ValidationError):
        IncidentEvent(**incident, raw_log="x" * 8001)
    ok = IncidentEvent(**incident, raw_log="x" * 8000)
    assert ok.raw_log is not None


def test_approval_interrupt_payload_carries_operation_link():
    """D14: the interrupt payload names the operation the approval
    authorizes — the queue renders decisions, not incident ids."""
    fields = set(ApprovalInterruptPayload.model_fields)
    assert {"thread_id", "operation_id", "incident_fp", "service", "action",
            "target", "risk_class", "confidence", "rca_summary",
            "citations", "dry_run", "expires_at"} <= fields