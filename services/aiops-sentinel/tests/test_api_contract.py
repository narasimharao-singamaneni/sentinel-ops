"""Task 5.4 — API contract: the frozen v1 executions field set, the
ApprovalItem composition, the analyze endpoint, and the acknowledge
claim (design: "additive-only is a compatibility contract, tested").

The harness (conftest's ``api_client``) drives the REAL app's route
handlers via ASGITransport with lifespan bypassed — production handlers
against a real tmp-file SQLite store. Zero mocks (D12): every double is a
constructor injection; rows are seeded through the SAME store functions
the graph paths use. The analyze endpoint's graph seam (5.4b) is a
protocol-shaped stub recording the invoke — derivation and response
composition tested in isolation, with the REAL graph behind the endpoint
in dedicated end-to-end tests (StubLLM injected through compile_graph).
The never-5xx proof (5.4b) drives the REAL QwenStructuredLLM wrapper
against a real loopback server cycling pathological responses — no mock
transport anywhere near the LLM surface.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from aiops_sentinel import api, cli
from aiops_sentinel.api import _derive_incident, _thread_id_for
from aiops_sentinel.config import get_settings
from aiops_sentinel.graph.state import (
    AnalyzeRequest,
    Citation,
    ExecutionRecord,
    LLMCitation,
    RCAResult,
    RoiReport,
)
from aiops_sentinel.graph.workflow import DURABILITY
from aiops_sentinel.llm.client import QwenStructuredLLM
from aiops_sentinel.store.approvals import get_approval
from aiops_sentinel.store.db import parse_utc
from aiops_sentinel.store.operations import attempt_count, get_operation
from conftest import DEFAULT_THREAD, person_api_cache
from test_graph import StubLLM, arm_execute_routes, rca_output, seed_chunk
from test_hitl import _counts, approval_llm, approval_state, open_graph

# ---------------------------------------------------------------------------
# The frozen v1 contract — verbatim from the v1 design + README
# (archive/2026-09-27 design.md: {"executions": [{incident_id, status,
# timestamp, dry_run: true}]}). The contract is the FIELD SET, not the
# values: v2 maps incident_id <- incident_fp, dry_run is always False
# (v2 executes for real), status carries attempt-level values.
# ---------------------------------------------------------------------------

V1_EXECUTION_FIELDS = frozenset({"incident_id", "status", "timestamp", "dry_run"})

# The additive set the design names — v2 evidence fields + D14 linkage.
# The full ExecutionRead is exactly V1 | this set (asserted below).
ADDITIVE_EXECUTION_FIELDS = frozenset(
    {
        # v2 additive (design line: "+execution_id, +thread_id, +mode,
        # +model, +trace_id, +action, +target, +duration_ms")
        "execution_id",
        "thread_id",
        "mode",
        "model",
        "trace_id",
        "action",
        "target",
        "duration_ms",
        # D14 additive ("+operation_id, +attempt_no, +request_id")
        "operation_id",
        "attempt_no",
        "request_id",
    }
)


def _thread(letter: str) -> str:
    """A distinct valid thread id per test row (incident-{fp16}-{uuid8})."""
    return f"incident-{letter * 16}-{letter * 8}"


# ---------------------------------------------------------------------------
# GET /api/v1/executions — the frozen field set (certify contract)
# ---------------------------------------------------------------------------


async def test_executions_v1_field_set_frozen_and_additive(
    api_client, db, seed_operation, seed_attempt, ts
):
    """The additive-only contract: every row's key set is EXACTLY the v1
    field set unioned with the additive set — v1 fields present and
    unchanged in meaning, nothing removed, nothing silently renamed."""
    op_id = await seed_operation()
    attempt = await seed_attempt(op_id, status="SUCCEEDED")

    resp = await api_client.get("/api/v1/executions")
    assert resp.status_code == 200
    executions = resp.json()["executions"]
    assert len(executions) == 1
    row = executions[0]

    # The frozen contract: the FIELD SET, exactly.
    assert frozenset(row.keys()) == V1_EXECUTION_FIELDS | ADDITIVE_EXECUTION_FIELDS

    # v1 fields keep their v1 MEANING (mapped, per ExecutionRead's contract).
    assert row["incident_id"] == "f" * 16  # <- operations.incident_fp
    assert row["status"] == "SUCCEEDED"  # attempt-level status
    assert row["timestamp"] == attempt["started_at"]
    assert row["dry_run"] is False  # v2 executes for real

    # Additive fields carry the D14/v2 evidence.
    assert row["execution_id"] == attempt["attempt_id"]
    assert row["operation_id"] == op_id
    assert row["attempt_no"] == 1
    assert row["thread_id"] == DEFAULT_THREAD
    assert row["mode"] == "approved"
    assert row["action"] == "flush_cache"
    assert row["target"] == "person-api"
    assert row["model"]  # QWEN_MODEL at decision time
    assert row["duration_ms"] == 42  # seed_attempt stamps 42


async def test_executions_filters(api_client, db, seed_operation, seed_attempt, ts):
    """status / since / operation_id filters pass through to the store's
    list query (design: "Query params kept; +status, +since, +operation_id
    optional filters")."""
    op_a = await seed_operation(thread_id=_thread("a"))
    op_b = await seed_operation(thread_id=_thread("b"))
    await seed_attempt(op_a, thread_id=_thread("a"), status="SUCCEEDED")
    await seed_attempt(op_b, thread_id=_thread("b"), status="FAILED")

    all_rows = (await api_client.get("/api/v1/executions")).json()["executions"]
    assert len(all_rows) == 2

    succeeded = (
        await api_client.get("/api/v1/executions", params={"status": "SUCCEEDED"})
    ).json()["executions"]
    assert [r["operation_id"] for r in succeeded] == [op_a]

    failed = (
        await api_client.get("/api/v1/executions", params={"status": "FAILED"})
    ).json()["executions"]
    assert [r["operation_id"] for r in failed] == [op_b]

    by_op = (
        await api_client.get(
            "/api/v1/executions", params={"operation_id": op_b}
        )
    ).json()["executions"]
    assert [r["operation_id"] for r in by_op] == [op_b]

    # since is started_at >= — a future cutoff empties the set.
    future = ts(3600)
    empty = (
        await api_client.get("/api/v1/executions", params={"since": future})
    ).json()["executions"]
    assert empty == []

    recent = (
        await api_client.get("/api/v1/executions", params={"since": ts(-300)})
    ).json()["executions"]
    assert len(recent) == 2


# ---------------------------------------------------------------------------
# GET /api/v1/approvals — ApprovalItem composition (row + operation + chunk)
# ---------------------------------------------------------------------------


async def _seed_chunk(db, chunk_id: str, *, risk_class: str | None = None) -> None:
    """One rag_chunks row with frontmatter meta (raw INSERT — the FTS5
    table has no store helper for arbitrary test chunks; test_store.py
    precedent). risk_class None writes meta WITHOUT the key (the absent
    case)."""
    meta: dict = {}
    if risk_class is not None:
        meta["risk_class"] = risk_class
    await db.execute(
        "INSERT INTO rag_chunks (chunk_id, doc_id, section, body, meta_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (chunk_id, "runbook-pool-exhaustion", "Resolution", "flush the cache",
         json.dumps(meta)),
    )
    await db.commit()


def _evidence(citations: list[dict], rca_summary: str = "pool exhausted — restart") -> str:
    """The gate's evidence_json shape (nodes.py: citations + trace/request
    ids + rca_summary — one derivation, the queue renders it verbatim)."""
    return json.dumps(
        {
            "citations": citations,
            "trace_id": "trace-seed",
            "request_id": "req-1",
            "rca_summary": rca_summary,
        }
    )


_CHUNK_CITATION = {
    "kind": "chunk",
    "ref": "chunk-abc123",
    "quote": "flush the cache",
    "verified": False,
}


async def test_approvals_default_pending_and_full_composition(
    api_client, db, seed_approval, seed_operation, ts
):
    """Default status=PENDING; the item composes from the approval row +
    its operation (dry_run, citations, rca_summary) + the cited chunk's
    runbook frontmatter (runbook_risk_hint). Terminal fields are None on a
    PENDING row."""
    await _seed_chunk(db, "chunk-abc123", risk_class="high")
    await seed_operation(
        evidence_json=_evidence([_CHUNK_CITATION], "pool exhausted — flush first")
    )
    await seed_approval(
        status="PENDING", decided_at=None, approved_by=None, note=None
    )
    # A settled row that the default filter must NOT return.
    await seed_approval(
        thread_id=_thread("x"),
        status="REJECTED",
        decided_at=ts(-20),
        approved_by="ops",
        note="not worth it",
    )

    resp = await api_client.get("/api/v1/approvals")
    assert resp.status_code == 200
    items = resp.json()["approvals"]
    assert len(items) == 1  # default: PENDING only
    item = items[0]

    # From the approval row.
    assert item["thread_id"] == DEFAULT_THREAD
    assert item["service"] == "person-api"
    assert item["action"] == "flush_cache"
    assert item["risk_class"] == "high"
    assert item["confidence"] == 0.9
    assert item["status"] == "PENDING"
    assert item["decided_at"] is None
    assert item["approved_by"] is None
    assert item["note"] is None
    assert item["expires_at"]  # the TTL the approver sees

    # From the operation row (frozen at decision time).
    assert item["dry_run"]["action"] == "flush_cache"
    assert item["dry_run"]["preview"]["flush_count_before"] == 3
    assert item["rca_summary"] == "pool exhausted — flush first"
    assert item["citations"][0]["ref"] == "chunk-abc123"
    assert item["citations"][0]["kind"] == "chunk"

    # From the cited chunk's frontmatter (D8 — shown, never routing).
    assert item["runbook_risk_hint"] == "high"


async def test_approvals_runbook_risk_hint_none_when_chunk_absent(
    api_client, db, seed_approval, seed_operation
):
    """A citation whose chunk is not in the corpus (or meta without
    risk_class) yields runbook_risk_hint None — the hint is best-effort,
    never a routing input (D8)."""
    await _seed_chunk(db, "chunk-no-meta", risk_class=None)  # meta lacks the key
    await seed_operation(
        evidence_json=_evidence(
            [
                {**_CHUNK_CITATION, "ref": "chunk-no-meta"},
                {**_CHUNK_CITATION, "ref": "chunk-missing"},  # not in corpus
            ]
        )
    )
    await seed_approval(status="PENDING", decided_at=None, approved_by=None)

    items = (await api_client.get("/api/v1/approvals")).json()["approvals"]
    assert items[0]["runbook_risk_hint"] is None
    assert len(items[0]["citations"]) == 2  # citations survive regardless


async def test_approvals_decision_history_terminal_statuses(
    api_client, db, seed_approval, ts
):
    """The decision-history view polls ?status=REJECTED,EXPIRED,ACKNOWLEDGED
    — settled rows render from the additive terminal fields; PENDING and
    APPROVED rows stay out (an APPROVED row's outcome is the operation's).
    """
    await seed_approval(
        thread_id=_thread("r"),
        status="REJECTED",
        decided_at=ts(-20),
        approved_by="ops",
        note="duplicate of #41",
    )
    await seed_approval(
        thread_id=_thread("e"),
        status="EXPIRED",
        decided_at=ts(-10),
        approved_by=None,
    )
    await seed_approval(
        thread_id=_thread("k"),
        status="ACKNOWLEDGED",
        decided_at=ts(-5),
        approved_by="oncall",
        note="fixed manually",
    )
    await seed_approval(thread_id=_thread("p"), status="PENDING")
    await seed_approval(
        thread_id=_thread("a"),
        status="APPROVED",
        decided_at=ts(-40),
        approved_by="ops",
    )

    resp = await api_client.get(
        "/api/v1/approvals",
        params={"status": "REJECTED,EXPIRED,ACKNOWLEDGED"},
    )
    assert resp.status_code == 200
    items = resp.json()["approvals"]
    assert {i["status"] for i in items} == {"REJECTED", "EXPIRED", "ACKNOWLEDGED"}
    rejected = next(i for i in items if i["status"] == "REJECTED")
    assert rejected["approved_by"] == "ops"
    assert rejected["note"] == "duplicate of #41"
    assert rejected["decided_at"]

    # Default stays PENDING-only: the settled rows never leak in.
    default = (await api_client.get("/api/v1/approvals")).json()["approvals"]
    assert [i["status"] for i in default] == ["PENDING"]


async def test_approvals_ordered_created_at_asc(
    api_client, db, seed_approval, ts
):
    """created_at ASC — the queue renders oldest-first (design: "Ordered by
    created_at asc")."""
    for letter, offset in (("a", -90), ("b", -60), ("c", -30)):
        await seed_approval(
            thread_id=_thread(letter),
            status="PENDING",
            decided_at=None,
            approved_by=None,
            created_at=ts(offset),
        )

    items = (await api_client.get("/api/v1/approvals")).json()["approvals"]
    assert [i["thread_id"] for i in items] == [
        _thread("a"),
        _thread("b"),
        _thread("c"),
    ]


# ---------------------------------------------------------------------------
# POST /api/v1/analyze (Task 5.4b) — wire contract + derivation
# ---------------------------------------------------------------------------
#
# The byte-compatibility contract: AnalyzeRequest's field set is EXACTLY what
# person-api's SentinelErrorReporterMiddleware posts (_build_event — pinned
# independently in person-api's test_error_reporter._assert_event_shape).
# The derivation is v1's normalizer behavior (app/normalizer.py at git HEAD).

REPORTER_EVENT_FIELDS = frozenset(
    {
        "service",
        "method",
        "path",
        "status_code",
        "timestamp",
        "request_id",
        "trace_id",
        "span_id",
        "error_detail",
    }
)

# A body in the reporter's exact wire shape (all nine fields, the shapes
# _build_event produces: 32-hex trace, 16-char span, ISO-8601 timestamp).
REPORTER_BODY = {
    "service": "person-api",
    "method": "GET",
    "path": "/api/v1/workers",
    "status_code": 503,
    "timestamp": "2026-12-04T12:00:00+00:00",
    "request_id": "req-42",
    "trace_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
    "span_id": "0123456789abcdef",
    "error_detail": "TimeoutError: connection pool exhausted after 5s",
}


def test_analyze_request_field_set_matches_reporter():
    """The frozen wire contract: the field set, exactly — nothing removed,
    nothing renamed, nothing required that v1 tolerated missing (all fields
    optional on the request model; v1's normalizer kept that tolerance)."""
    assert frozenset(AnalyzeRequest.model_fields.keys()) == REPORTER_EVENT_FIELDS


def test_derive_incident_full_wire():
    """Every derived field from a full reporter body: path -> endpoint,
    exception name -> signature/type, exact fingerprint formula, v1's exact
    raw_log shape (method/path coerced, status/request_id rendered raw)."""
    inc = _derive_incident(AnalyzeRequest(**REPORTER_BODY))
    assert inc.service == "person-api"
    assert inc.endpoint == "/api/v1/workers"
    assert inc.error_signature == "TimeoutError"
    assert inc.error_type == "TimeoutError"
    assert inc.timestamp == datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert inc.trace_id == REPORTER_BODY["trace_id"]
    assert inc.request_id == "req-42"
    assert inc.raw_log == (
        "service=person-api GET /api/v1/workers status=503 "
        "request_id=req-42 trace_id=" + REPORTER_BODY["trace_id"] +
        " :: TimeoutError: connection pool exhausted after 5s"
    )
    # Canonical fingerprint (state.py:46) — sha256(service|sig|endpoint)[:16].
    assert inc.fingerprint == hashlib.sha256(
        b"person-api|TimeoutError|/api/v1/workers"
    ).hexdigest()[:16]


def test_derive_incident_timestamp_normalization():
    """Malformed stays a 400's job (tested via the endpoint); here the
    normalization rules: naive -> assume UTC, offset-bearing -> convert,
    absent/blank -> now."""
    assert _derive_incident(
        AnalyzeRequest(timestamp="2026-12-04T12:00:00")
    ).timestamp == datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert _derive_incident(
        AnalyzeRequest(timestamp="2026-12-04T17:30:00+05:30")
    ).timestamp == datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert _derive_incident(
        AnalyzeRequest(timestamp="2026-12-04T12:00:00Z")
    ).timestamp == datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    before = datetime.now(timezone.utc)
    inc = _derive_incident(AnalyzeRequest(timestamp="   "))
    after = datetime.now(timezone.utc)
    assert before <= inc.timestamp <= after


def test_derive_incident_signature_variants():
    """error_detail -> signature: text before the first ':' (stripped);
    absent/blank detail or an empty prefix -> "unknown"; no colon -> the
    whole text is the signature and error_type stays None."""
    assert _derive_incident(AnalyzeRequest()).error_signature == "unknown"
    assert _derive_incident(AnalyzeRequest(error_detail="  ")).error_signature == "unknown"
    blank_prefix = _derive_incident(AnalyzeRequest(error_detail=": boom"))
    assert blank_prefix.error_signature == "unknown"
    assert blank_prefix.error_type is None
    no_colon = _derive_incident(AnalyzeRequest(error_detail="boom"))
    assert no_colon.error_signature == "boom"
    assert no_colon.error_type is None
    padded = _derive_incident(
        AnalyzeRequest(error_detail=" TimeoutError : pool exhausted")
    )
    assert padded.error_signature == "TimeoutError"
    assert padded.error_type == "TimeoutError"


def test_derive_incident_json_detail_unwrapped():
    """FastAPI-style JSON bodies ({"detail": "..."} — every HTTPException
    5xx, e.g. the concurrency limiter's rejections) unwrap before signature
    derivation: the raw body's first ':' sits inside {"detail": and would
    derive the garbage signature {"detail", silently defeating RAG recall
    (certify run 6). raw_log keeps the FULL body as honest evidence.
    Non-string / non-JSON / unparseable details fall through to v1's
    colon split unchanged."""
    body = (
        '{"detail": "Too many concurrent requests. '
        'Please try again shortly."}'
    )
    inc = _derive_incident(AnalyzeRequest(error_detail=body))
    assert inc.error_signature == (
        "Too many concurrent requests. Please try again shortly."
    )
    assert inc.error_type is None
    assert body in inc.raw_log  # full body kept, not the unwrapped text

    # a colon inside the unwrapped detail still splits (exception-name shape)
    inner = _derive_incident(
        AnalyzeRequest(error_detail='{"detail": "TimeoutError: pool exhausted"}')
    )
    assert inner.error_signature == "TimeoutError"
    assert inner.error_type == "TimeoutError"

    # non-string detail -> falls through to v1's colon split (unchanged)
    listy = _derive_incident(
        AnalyzeRequest(error_detail='{"detail": [{"loc": ["body"]}]}')
    )
    assert listy.error_signature == '{"detail"'

    # JSON-ish but unparseable -> colon split on the raw text
    broken = _derive_incident(AnalyzeRequest(error_detail='{"detail": oops'))
    assert broken.error_signature == '{"detail"'


def test_derive_incident_synthetic_trace_and_defaults():
    """v1's tolerances kept: synthetic trace prefix (the prefix IS the
    synthetic-origin record), falsy service -> default, raw_log renders
    None status/request_id raw (v1 behavior) and caps at the schema's 8000."""
    inc = _derive_incident(AnalyzeRequest())
    assert inc.trace_id.startswith("synthetic-")
    assert len(inc.trace_id) == len("synthetic-") + 32
    assert inc.service == "person-api"
    assert inc.endpoint is None
    assert "status=None" in inc.raw_log
    assert "request_id=None" in inc.raw_log
    assert _derive_incident(AnalyzeRequest(service="")).service == "person-api"
    long_detail = "x" * 9000
    assert len(_derive_incident(AnalyzeRequest(error_detail=long_detail)).raw_log) == 8000


def test_thread_id_scheme():
    """D4 rule 2: incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]} —
    sha256 OF the fingerprint string, unique per incident instance."""
    fp = "f" * 16
    tid = _thread_id_for(fp)
    assert tid.startswith("incident-")
    digest, suffix = tid[len("incident-"):].split("-")
    assert digest == hashlib.sha256(fp.encode()).hexdigest()[:16]
    assert len(suffix) == 8
    assert _thread_id_for(fp) != tid  # a fresh suffix every instance


class StubGraph:
    """Protocol-shaped graph double: records every invoke (state, config,
    durability) and returns a canned result (D12 — constructor injection,
    never mock.patch; conftest's api_client docstring anticipates the
    wiring). Composition is tested in isolation; the REAL graph behind the
    endpoint gets its own end-to-end tests below."""

    def __init__(self, result: dict):
        self.result = result
        self.invokes: list[tuple[dict, dict, str]] = []

    async def ainvoke(self, state, config, durability):
        self.invokes.append((state, config, durability))
        return self.result


def _canned_rca() -> dict:
    return RCAResult(
        root_cause="cache exhaustion",
        confidence=0.9,
        evidence_citations=[
            Citation(kind="chunk", ref="chunk-abc123", quote="flush the cache",
                     verified=True)
        ],
        dry_run_action="flush_cache",
        reasoning="cache counters show exhaustion",
        roi_inputs={"est_manual_minutes": 90},
    ).model_dump(mode="json")


def _canned_roi() -> dict:
    return RoiReport(
        manual_base_minutes=180.0,
        agent_seconds=12.5,
        tool_seconds=0.04,
        approval_wait_seconds=0.0,
        distinct_error_signatures=1,
        distinct_services=1,
        time_saved_minutes=179.79,
        adjustment_factors={
            "signature_adjustment": 0.0,
            "service_adjustment": 0.0,
            # v3 D2: 60 x confidence (conf 0.9 -> 54), not v1's 60 x (1-conf).
            "confidence_adjustment": 54.0,
        },
        writeback_status="ok",
    ).model_dump(mode="json")


def _canned_execution() -> dict:
    return ExecutionRecord(
        execution_id="att-" + "e" * 32,
        operation_id="op-" + "d" * 32,
        attempt_no=1,
        thread_id=DEFAULT_THREAD,
        incident_fp="f" * 16,
        action="flush_cache",
        target="person-api",
        mode="auto",
        status="SUCCEEDED",
        model="Qwen4-35B-A3B-oQ4e-mtp",
        trace_id="trace-abc",
        request_id="req-xyz",
        started_at="2026-12-06T12:00:00.000Z",
        finished_at="2026-12-06T12:00:01.000Z",
        duration_ms=1000,
    ).model_dump(mode="json")


def _terminal_result(
    mode: str, *, execution: dict | None = None, degraded: bool = False
) -> dict:
    """A canned FINAL state shaped exactly as the nodes shape it: the gate
    always sets policy, finalize always sets roi, MANUAL_REVIEW builds no
    dry_run — and the execute node's tool-error path sets NEITHER
    execution NOR operation_id, only degraded (nodes.py:610/617)."""
    result: dict = {
        "rca": _canned_rca(),
        "dry_run": None if mode == "MANUAL_REVIEW" else {
            "action": "flush_cache",
            "target": "person-api",
            "preview": {"expected_effect": "canned", "flush_count_before": 3},
            "reversible": False,
            "approval_id": None,
        },
        "incident_id": "42",
        "degraded": degraded,
        "policy": {
            "mode": mode,
            "risk_class": "low" if mode == "AUTO" else None,
            "reasons": [],
        },
        "roi": _canned_roi(),
    }
    if execution is not None:
        result["execution"] = execution
    return result


async def test_analyze_malformed_timestamp_400_before_graph(api_client, db):
    """v1's _validate_iso behavior: a malformed timestamp is a 400 — and
    derivation runs BEFORE the graph is touched (validation precedes
    infrastructure access)."""
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    resp = await api_client.post(
        "/api/v1/analyze", json={**REPORTER_BODY, "timestamp": "not-a-timestamp"}
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "timestamp must be ISO-8601"
    assert stub.invokes == []


async def test_analyze_terminal_manual_review_passthrough(api_client, db):
    """Terminal MANUAL_REVIEW composition: RCA + ROI ride through verbatim,
    dry_run/approval/execution stay None, and the recorded invoke pins the
    derivation, the thread scheme, and D4's call-site rules (the DURABILITY
    constant, never a retyped literal)."""
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)
    assert resp.status_code == 200
    data = resp.json()

    # analysis_id IS the thread id — D4 rule 2's scheme, end to end.
    tid = data["analysis_id"]
    assert tid.startswith("incident-")
    digest, suffix = tid[len("incident-"):].split("-")
    assert len(digest) == 16 and len(suffix) == 8

    assert data["incident_id"] == "42"
    assert data["root_cause"] == "cache exhaustion"
    assert data["confidence"] == 0.9
    assert data["reasoning"] == "cache counters show exhaustion"
    assert data["citations"][0]["verified"] is True
    assert data["recommended_action"] == "flush_cache"
    assert data["dry_run"] is None  # MANUAL_REVIEW builds no dry run
    assert data["policy_mode"] == "MANUAL_REVIEW"
    assert data["approval"] is None
    assert data["execution"] is None
    assert data["fallback"] is False
    assert data["roi"]["manual_base_minutes"] == 180.0  # passthrough, verbatim
    assert data["roi"]["writeback_status"] == "ok"

    # The invoke: derivation + D4's call-site rules.
    assert len(stub.invokes) == 1
    state, config, durability = stub.invokes[0]
    assert durability == DURABILITY == "sync"
    assert state["thread_id"] == tid
    assert config == {"configurable": {"thread_id": tid}}
    incident = state["incident"]
    assert incident["endpoint"] == "/api/v1/workers"
    assert incident["error_signature"] == "TimeoutError"
    assert incident["error_type"] == "TimeoutError"
    assert incident["service"] == "person-api"
    assert incident["trace_id"] == REPORTER_BODY["trace_id"]
    assert "span_id" not in incident  # D13: accepted on the wire, not carried
    expected_fp = hashlib.sha256(
        b"person-api|TimeoutError|/api/v1/workers"
    ).hexdigest()[:16]
    assert incident["fingerprint"] == expected_fp
    # The thread's digest half is sha256 OF the fingerprint (design D4 rule 2).
    assert digest == hashlib.sha256(expected_fp.encode()).hexdigest()[:16]
    assert incident["raw_log"] == (
        "service=person-api GET /api/v1/workers status=503 "
        "request_id=req-42 trace_id=" + REPORTER_BODY["trace_id"] +
        " :: TimeoutError: connection pool exhausted after 5s"
    )


async def test_analyze_terminal_auto_passthrough(api_client, db):
    """Terminal AUTO composition: the inline execution record rides through,
    approval stays None (AUTO never pauses), dry_run frozen at the gate."""
    execution = _canned_execution()
    stub = StubGraph(_terminal_result("AUTO", execution=execution))
    api.app.state.graph = stub
    resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["policy_mode"] == "AUTO"
    assert data["approval"] is None
    assert data["execution"]["execution_id"] == execution["execution_id"]
    assert data["execution"]["status"] == "SUCCEEDED"
    assert data["execution"]["mode"] == "auto"
    assert data["execution"]["attempt_no"] == 1
    assert data["dry_run"]["action"] == "flush_cache"
    assert data["roi"]["approval_wait_seconds"] == 0.0


async def test_analyze_auto_tool_error_degrades_without_execution(api_client, db):
    """The execute node's tool-error path returns {"degraded": True} with NO
    execution key — the handler renders execution None via result.get, never
    a KeyError (the never-None trap)."""
    stub = StubGraph(_terminal_result("AUTO", degraded=True))
    api.app.state.graph = stub
    resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["policy_mode"] == "AUTO"
    assert data["execution"] is None
    assert data["degraded"] is True


async def test_analyze_stamps_received_at_at_entry(api_client, db):
    """v3 D1: the analyze entry stamps the server clock at entry — the
    basis of ROI's agent_seconds, never the event's own timestamp. The
    stub records the invoke: the initial state carries received_at,
    aware and within the request window."""
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    before = datetime.now(timezone.utc)
    resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)
    after = datetime.now(timezone.utc)
    assert resp.status_code == 200
    state, _config, _durability = stub.invokes[0]
    received = state["received_at"]
    assert isinstance(received, datetime)
    assert received.tzinfo is not None
    assert before - timedelta(seconds=5) <= received <= after + timedelta(seconds=5)


# ---------------------------------------------------------------------------
# End-to-end: the REAL graph behind the endpoint (StubLLM via compile_graph)
# ---------------------------------------------------------------------------


async def test_analyze_end_to_end_auto_executes_inline(
    api_client, db, settings, http, remote
):
    """The headline AUTO path through the endpoint: whitelisted low-risk +
    confidence floor + a verified runbook citation -> inline execution,
    SUCCEEDED record, checked ROI write-back — all in one POST."""
    cid = await seed_chunk(db, meta={"manual_triage_base_minutes": 120})
    arm_execute_routes(remote, action="flush_cache")
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9,
            citations=[LLMCitation(ref=cid, quote="cache exhausted")],
        )
    )
    async with open_graph(db, settings, http, llm) as (graph, _cfg):
        api.app.state.graph = graph
        resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)

    assert resp.status_code == 200
    data = resp.json()
    assert data["policy_mode"] == "AUTO"
    assert data["approval"] is None
    assert data["incident_id"] == "42"  # best-effort ingest landed
    execution = data["execution"]
    assert execution["status"] == "SUCCEEDED"
    assert execution["mode"] == "auto"
    assert execution["attempt_no"] == 1
    assert execution["action"] == "flush_cache"
    assert execution["target"] == "person-api"
    assert data["dry_run"]["action"] == "flush_cache"
    assert data["dry_run"]["preview"]["flush_count_before"] == 3
    assert data["citations"][0]["verified"] is True
    assert data["roi"]["writeback_status"] == "ok"
    assert data["roi"]["manual_base_minutes"] == 120  # top-citation frontmatter
    assert data["roi"]["approval_wait_seconds"] == 0.0
    assert data["fallback"] is False
    assert data["degraded"] is False
    assert "POST /api/v1/remediation/flush_cache" in remote.paths_called()
    assert data["analysis_id"].startswith("incident-")


async def test_analyze_end_to_end_paused_at_approval(
    api_client, db, settings, http, remote
):
    """The APPROVAL_REQUIRED pause through the endpoint: policy_mode
    APPROVAL_REQUIRED, the approval summary read FROM the row the gate
    inserted before the interrupt (one truth — same expires_at source),
    provisional ROI (approval_wait 0.0, never written here — finalize owns
    the authoritative report after resume), and the mutation surface
    untouched."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="reset_pool")
    llm = approval_llm(cid)  # reset_pool 0.9 — high risk regardless
    async with open_graph(db, settings, http, llm) as (graph, _cfg):
        api.app.state.graph = graph
        resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)

    assert resp.status_code == 200
    data = resp.json()
    assert data["policy_mode"] == "APPROVAL_REQUIRED"
    assert data["execution"] is None
    assert data["dry_run"]["action"] == "reset_pool"
    assert data["citations"][0]["verified"] is True

    approval = data["approval"]
    assert approval is not None
    assert approval["required"] is True
    assert approval["expires_at"]
    # The row the handler read — same source, same value (D4 rule 1: the
    # gate inserts the row BEFORE the interrupt, so it is guaranteed).
    row = await get_approval(db, data["analysis_id"])
    assert row is not None
    assert row["status"] == "PENDING"
    assert row["mode"] == "approval"
    assert datetime.fromisoformat(
        approval["expires_at"].replace("Z", "+00:00")
    ) == parse_utc(row["expires_at"])
    # TTL window: created now, APPROVAL_TTL_MINUTES (30) out.
    now = datetime.now(timezone.utc)
    assert now + timedelta(minutes=29) <= parse_utc(row["expires_at"])
    assert parse_utc(row["expires_at"]) <= now + timedelta(minutes=31)

    # Provisional ROI: policy is None in the paused state -> approval_wait
    # 0.0 (verified), and compute_roi NEVER writes — the write-back is
    # finalize's job after resume.
    assert data["roi"]["approval_wait_seconds"] == 0.0
    assert data["roi"]["writeback_status"] == "not_attempted"
    assert data["roi"]["manual_base_minutes"] == 180.0  # no frontmatter -> fallback

    # The operation row is PENDING (the gate inserted it before pausing)...
    async with db.execute(
        "SELECT status FROM operations WHERE thread_id = ?",
        (data["analysis_id"],),
    ) as cur:
        assert (await cur.fetchone())[0] == "PENDING"
    # ...and the mutation surface was NOT touched — paused before execute.
    assert not any("remediation" in p for p in remote.paths_called())


# ---------------------------------------------------------------------------
# Never-5xx (design:1130): every LLM failure rides the graph's fallback.
# The REAL QwenStructuredLLM wrapper drives a REAL loopback server cycling
# pathological responses — no mock transport anywhere near the LLM surface.
# ---------------------------------------------------------------------------


def _closed_port() -> int:
    """A loopback port nothing listens on — connect refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _chat_envelope(content: str) -> bytes:
    return json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": content}}]}
    ).encode()


def _pathology_body(mode: str) -> tuple[int, bytes]:
    if mode == "500":
        return 500, b'{"error": "boom"}'
    if mode == "malformed":
        return 200, b'{"choices": [tru'  # unparseable JSON body
    if mode == "empty_choices":
        return 200, b'{"choices": []}'  # v1's H2 IndexError shape
    if mode == "choice_not_dict":
        return 200, b'{"choices": ["oops"]}'  # v5 4.2: element not a dict
    if mode == "message_not_dict":
        return 200, b'{"choices": [{"message": "oops"}]}'  # v5 4.2: message not a dict
    if mode == "empty_content":
        return 200, _chat_envelope("")
    if mode == "wrong_shape":
        return 200, _chat_envelope('{"nope": true}')  # valid JSON, wrong shape
    return 200, _chat_envelope("ignored")


def _http_response(status: int, body: bytes) -> bytes:
    reason = {200: "OK", 500: "Internal Server Error"}.get(status, "Error")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode() + body


class _PathologicalLLMServer:
    """A real loopback HTTP server answering the wrapper's POSTs per the
    current pathological mode; the test flips ``mode`` between POSTs."""

    def __init__(self) -> None:
        self.mode = "500"
        self.requests = 0
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            if length:
                await reader.readexactly(length)
            self.requests += 1
            if self.mode == "slow":
                await asyncio.sleep(1.0)  # longer than the wrapper's timeout
            status, body = _pathology_body(self.mode)
            writer.write(_http_response(status, body))
            await writer.drain()
        except (OSError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            pass  # the client gave up (the timeout case) — nothing to answer
        finally:
            writer.close()


async def test_analyze_never_5xx_under_llm_pathology(
    api_client, db, settings, http, remote
):
    """The never-5xx posture (design:1130): connect-refused, HTTP 500,
    malformed JSON, empty choices, non-dict choices element, non-dict
    message, empty content, wrong-shape JSON (repair retry fires — two
    attempts), and a response slower than the timeout budget ALL ride the
    graph's server-constructed fallback RCA — every one answers 200, never
    a 5xx, never an AttributeError (v5 task 4.2's element-type guards)."""
    arm_execute_routes(remote)  # every pathological path still reaches finalize
    server = _PathologicalLLMServer()
    await server.start()
    cases = [
        ("refused", "llm_unavailable"),        # connect refused
        ("500", "llm_unavailable"),            # HTTP 500
        ("malformed", "llm_unavailable"),      # unparseable JSON body
        ("empty_choices", "llm_unavailable"),  # empty choices list
        ("choice_not_dict", "llm_unavailable"),  # choices[0] is a str
        ("message_not_dict", "llm_unavailable"),  # message is a str
        ("empty_content", "llm_unavailable"),  # empty assistant content
        ("wrong_shape", "validation_failed"),  # 2 attempts (one repair retry)
        ("slow", "timeout"),                   # exceeds LLM_TIMEOUT_SECONDS
    ]
    try:
        for mode, expected_reason in cases:
            if mode == "refused":
                base_url = f"http://127.0.0.1:{_closed_port()}"
            else:
                server.mode = mode
                base_url = f"http://127.0.0.1:{server.port}"
            wrapper_settings = settings.model_copy(
                update={"QWEN_BASE_URL": base_url, "LLM_TIMEOUT_SECONDS": 0.3}
            )
            llm = QwenStructuredLLM(wrapper_settings)
            before = server.requests
            async with open_graph(db, settings, http, llm) as (graph, _cfg):
                api.app.state.graph = graph
                resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)

            # The headline: never 5xx — every pathology rides the fallback.
            assert resp.status_code == 200, f"{mode}: {resp.status_code} {resp.text}"
            data = resp.json()
            assert data["fallback"] is True
            assert data["fallback_reason"] == expected_reason
            assert data["policy_mode"] == "MANUAL_REVIEW"
            assert data["root_cause"] == "llm_unavailable"
            assert data["confidence"] == 0.0
            assert data["degraded"] is True
            if mode == "wrong_shape":
                # D7's exactly-one repair retry: two HTTP attempts, both
                # wrong-shape -> validation_failed.
                assert server.requests - before == 2
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# v5 D5 (task 4.1, M6) containment: unexpected internal faults ride the
# app-level handler — structured JSON 500, traceback server-side only.
# ---------------------------------------------------------------------------


async def test_unhandled_graph_fault_is_a_contained_structured_500(
    db, settings, http, remote, caplog
):
    """A StructuredLLM stub — constructor-injected through the graph
    factory's seam (the no-mock rule's protocol-injection seam) — raises
    RuntimeError, a class OUTSIDE the LLMUnavailable surface the nodes map
    (diagnose_rca catches LLMUnavailable, not Exception). The fault sails
    through the REAL graph to the app-level handler: structured JSON 500,
    no ``Traceback`` in the body, the traceback in the server log. No
    monkeypatching anywhere: the stub is a constructor argument, the graph
    and handler run for real.

    ServerErrorMiddleware always re-raises after sending the handler's
    response (Starlette design — the server observes the fault), so the
    client here opts out of exception propagation
    (``raise_app_exceptions=False``) — the same wire a real uvicorn-served
    caller sees."""
    arm_execute_routes(remote)
    llm = StubLLM(raises=RuntimeError("node crashed mid-diagnosis"))
    async with open_graph(db, settings, http, llm) as (graph, _cfg):
        api.app.state.graph = graph
        # Same boot wiring the api_client fixture performs (its transport
        # differs, so the state assignment is redone here).
        api.app.state.db = db
        api.app.state.settings = settings
        headers = {}
        if settings.CONTROL_TOKEN:
            headers["Authorization"] = f"Bearer {settings.CONTROL_TOKEN}"
        transport = httpx.ASGITransport(
            app=api.app, raise_app_exceptions=False
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://sentinel.test",
            headers=headers,
        ) as client:
            resp = await client.post("/api/v1/analyze", json=REPORTER_BODY)

    # Contained: structured JSON 500, stable generic body, fresh request id.
    assert resp.status_code == 500
    body = resp.json()
    assert set(body) == {"detail", "request_id"}
    assert body["request_id"]  # ties the caller's report to the log line
    assert "Traceback" not in resp.text  # no internals leak
    assert "RuntimeError" not in resp.text
    # Observable: the full traceback is in the server log.
    assert "node crashed mid-diagnosis" in caplog.text
    assert "Traceback" in caplog.text


async def test_analyze_4xx_and_200_postures_unchanged_by_the_handler(
    api_client,
):
    # v5 D5: FastAPI's own handlers keep precedence — bad input still
    # 4xxs (never the generic 500), and the handler only ever sees faults
    # the framework does not map. (The 200-on-LLM-failure posture is the
    # never-5xx harness above; this pins the 4xx side.)
    resp = await api_client.post("/api/v1/analyze", content=b"{not json",
                                 headers={"Content-Type": "application/json"})
    assert resp.status_code == 422
    assert "request_id" not in resp.text  # not the containment body


# ---------------------------------------------------------------------------
# Task 5.4d — POST /api/v1/approvals/{thread_id}/acknowledge (review round
# F3): the narrower third-terminal writer. Outcomes ACKNOWLEDGED |
# NOT_FOUND | ALREADY_DECIDED | EXPIRED — all 200; 422 only for malformed
# bodies. Never resumes the graph, never writes incident status (proven
# against the REAL graph below).
# ---------------------------------------------------------------------------


async def test_acknowledge_landed_claim_settles_row_and_operation_lockstep(
    api_client, db, seed_approval, seed_operation
):
    """A landed claim writes decided_at/approved_by/note on the row AND moves
    the gate's operation PENDING -> ACKNOWLEDGED in lockstep."""
    thread = _thread("k")
    op_id = await seed_operation(thread_id=thread)  # PENDING
    await seed_approval(thread_id=thread, status="PENDING", decided_at=None)
    resp = await api_client.post(
        f"/api/v1/approvals/{thread}/acknowledge",
        json={"acknowledged_by": "operator@test", "note": "already fixed"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ACKNOWLEDGED"
    assert "operator@test" in body["detail"]

    row = await get_approval(db, thread)
    assert row["status"] == "ACKNOWLEDGED"
    assert row["decided_at"]
    assert row["approved_by"] == "operator@test"  # the claim's writer column
    assert row["note"] == "already fixed"

    op = await get_operation(db, op_id)
    assert op["status"] == "ACKNOWLEDGED"
    assert op["settled_at"]  # terminal — retention-prunable


async def test_acknowledge_not_found_unknown_thread(api_client):
    """Unknown thread -> 200 NOT_FOUND (never a 5xx, never a resume)."""
    resp = await api_client.post(
        "/api/v1/approvals/incident-" + "0" * 16 + "-deadbeef/acknowledge",
        json={"acknowledged_by": "operator@test"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "NOT_FOUND"


async def test_acknowledge_already_decided_current_status_rides_detail(
    api_client, seed_approval
):
    """A decided row (any terminal status) -> 200 ALREADY_DECIDED with the
    row's current status in the detail — a second decision never lands."""
    for letter, status in (("a", "APPROVED"), ("r", "REJECTED"), ("e", "EXPIRED"), ("u", "AUTO_APPROVED")):
        thread = _thread(letter)
        await seed_approval(thread_id=thread, status=status)
        resp = await api_client.post(
            f"/api/v1/approvals/{thread}/acknowledge",
            json={"acknowledged_by": "operator@test"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ALREADY_DECIDED", status
        assert status in body["detail"]


async def test_acknowledge_expired_claim_miss_settles_row_and_operation(
    api_client, db, ts, seed_approval, seed_operation
):
    """PENDING past TTL: the claim enforces the expiry itself (D4 rule 3);
    the follow-up read settles the row EXPIRED and the operation EXPIRED in
    lockstep. Handler never invoked (no graph, no execution semantics)."""
    thread = _thread("x")
    op_id = await seed_operation(thread_id=thread)  # PENDING
    await seed_approval(
        thread_id=thread, status="PENDING", expires_at=ts(-60), decided_at=None
    )
    resp = await api_client.post(
        f"/api/v1/approvals/{thread}/acknowledge",
        json={"acknowledged_by": "operator@test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "EXPIRED"

    row = await get_approval(db, thread)
    assert row["status"] == "EXPIRED"
    assert row["decided_at"]  # settled — retention-prunable

    op = await get_operation(db, op_id)
    assert op["status"] == "EXPIRED"


async def test_acknowledge_malformed_body_422_never_5xx(api_client, seed_approval):
    """422 ONLY for malformed bodies (Pydantic validation); every valid
    request is a 200 lifecycle outcome."""
    thread = _thread("m")
    await seed_approval(thread_id=thread, status="PENDING", decided_at=None)
    url = f"/api/v1/approvals/{thread}/acknowledge"

    assert (await api_client.post(url, json={})).status_code == 422  # missing decider
    assert (
        await api_client.post(url, json={"acknowledged_by": ""})
    ).status_code == 422  # empty decider
    assert (
        await api_client.post(url, json={"acknowledged_by": "x" * 101})
    ).status_code == 422  # over the 100-char cap
    assert (
        await api_client.post(url, json={"acknowledged_by": "op", "note": "n" * 1001})
    ).status_code == 422  # note over the 1000-char cap

    # note optional — the minimal valid body lands the claim.
    resp = await api_client.post(url, json={"acknowledged_by": "op"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "ACKNOWLEDGED"


async def test_acknowledge_never_resumes_graph_never_writes_incident_status(
    api_client, db, settings, http, remote
):
    """The negative, against the REAL graph: a thread paused at the gate,
    acknowledged, stays PARKED — the claim settles the row + operation, the
    checkpointer still holds the interrupt, NO attempt row exists, NO
    mutation call happened, and the incident-status route was never
    written (the graph's execute node is the sole status writer, D9)."""
    arm_execute_routes(remote, action="reset_pool")
    llm = approval_llm()
    async with open_graph(db, settings, http, llm) as (graph, cfg):
        api.app.state.graph = graph
        # Pause the real graph at the gate (PENDING row + PENDING operation).
        out = await graph.ainvoke(approval_state(), config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out

        resp = await api_client.post(
            f"/api/v1/approvals/{DEFAULT_THREAD}/acknowledge",
            json={"acknowledged_by": "operator@test", "note": "handled manually"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ACKNOWLEDGED"

        # The thread is STILL parked — the interrupt survives the claim.
        snap = await graph.aget_state(cfg)
        assert len(snap.tasks) == 1 and snap.tasks[0].interrupts

    row = await get_approval(db, DEFAULT_THREAD)
    assert row["status"] == "ACKNOWLEDGED"
    # No attempt row: nothing executed (the gate's counts: 1 approval,
    # 1 operation, 0 attempts).
    async with db.execute("SELECT COUNT(*) FROM execution_attempts") as cur:
        assert (await cur.fetchone())[0] == 0
    # No mutation call, no incident-status write — the surface is untouched.
    assert not any("remediation" in p for p in remote.paths_called())
    assert not any(p.endswith("/status") for p in remote.paths_called())


# ---------------------------------------------------------------------------
# Task 5.5 — POST /api/v1/execute (THE BREAKING FLIP): the v2 request body
# {thread_id, approved, approved_by, note} and the six-outcome lifecycle
# response, ALWAYS 200 for valid requests. The route is the thin HTTP surface
# of compose_execute_decision (5.4c) — the lifecycle SEMANTICS are proven at
# the helper level in test_operations; these tests pin the ROUTE: the wire
# body is accepted, every outcome rides a 200, malformed bodies are 422
# (never 5xx), and the EXECUTED path drives the REAL graph — whose execute
# node writes the incident to EXECUTED through openwindow's guarded status
# route (the graph is the sole incident-status writer, D9). The miss
# outcomes wire graph=None: the claim missed, so the graph is NEVER resumed
# (touching it would fail the test — the helper's contract, through HTTP).
# ---------------------------------------------------------------------------


def _exec_thread(letter: str) -> str:
    return "incident-" + letter * 16 + "-" + "deadbeef"


async def test_execute_route_executed_via_real_graph(api_client, db, settings, http, remote):
    """Pause at the gate -> POST the v2 body: the claim lands, the graph
    resumes, the handler executes -> 200 EXECUTED with the recorded attempt
    attached, the row decided by the operator, and the incident-status write
    went through openwindow's guarded route (armed in arm_execute_routes)."""
    arm_execute_routes(remote, action="reset_pool")
    async with open_graph(db, settings, http, approval_llm()) as (graph, cfg):
        api.app.state.graph = graph
        out = await graph.ainvoke(approval_state(), config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out  # the gate paused

        resp = await api_client.post(
            "/api/v1/execute",
            json={
                "thread_id": DEFAULT_THREAD,
                "approved": True,
                "approved_by": "operator@test",
                "note": "looks safe",
            },
        )
        assert resp.status_code == 200  # always 200 for valid requests
        body = resp.json()
        assert body["status"] == "EXECUTED"
        assert body["operation_status"] == "SUCCEEDED"
        assert body["operation_id"]
        assert body["execution"]["attempt_no"] == 1
        assert body["execution"]["status"] == "SUCCEEDED"

        # The graph's execute node wrote the incident to EXECUTED through
        # openwindow's guarded status route — not the approve path.
        assert "POST /api/v1/incidents/42/status" in remote.paths_called()

    assert await _counts(db) == (1, 1, 1)
    row = await get_approval(db, DEFAULT_THREAD)
    assert row["status"] == "APPROVED"
    assert row["approved_by"] == "operator@test"
    assert row["note"] == "looks safe"


async def test_execute_route_rejected_via_real_graph(api_client, db, settings, http, remote):
    """approved=False: 200 REJECTED, the gate reads the ROW and rejects —
    NO execution row, NO mutation call, the incident untouched."""
    arm_execute_routes(remote, action="reset_pool")
    async with open_graph(db, settings, http, approval_llm()) as (graph, cfg):
        api.app.state.graph = graph
        out = await graph.ainvoke(approval_state(), config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out

        resp = await api_client.post(
            "/api/v1/execute",
            json={
                "thread_id": DEFAULT_THREAD,
                "approved": False,
                "approved_by": "operator@test",
                "note": "maintenance window",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "REJECTED"
        assert body["operation_status"] == "REJECTED"
        assert body["execution"] is None

    assert await _counts(db) == (1, 1, 0)  # no attempt row
    assert "POST /api/v1/remediation/reset_pool" not in remote.paths_called()
    row = await get_approval(db, DEFAULT_THREAD)
    assert row["status"] == "REJECTED"


async def test_execute_route_expired_claim_miss_settles_row_and_operation(
    api_client, db, ts, seed_approval, seed_operation
):
    """Claim miss on a PENDING row past TTL: 200 EXPIRED — the claim itself
    enforced the expiry (D4 rule 3); the follow-up read settles the row AND
    the operation in lockstep. graph=None: nothing is resumed."""
    thread = _exec_thread("x")
    op_id = await seed_operation(thread_id=thread)  # PENDING
    await seed_approval(
        thread_id=thread, status="PENDING", expires_at=ts(-60), decided_at=None
    )
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={"thread_id": thread, "approved": True, "approved_by": "operator@test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "EXPIRED"
    assert body["operation_id"] == op_id
    assert body["operation_status"] == "EXPIRED"

    row = await get_approval(db, thread)
    assert row["status"] == "EXPIRED"
    assert row["decided_at"]  # settled — retention-prunable
    op = await get_operation(db, op_id)
    assert op["status"] == "EXPIRED"


async def test_execute_route_already_decided_second_decision_never_lands(
    api_client, seed_approval, seed_operation
):
    """Claim miss on a decided row: 200 ALREADY_DECIDED — a second dashboard
    click or a replayed POST can never decide twice (D9). The graph is NOT
    resumed (graph=None proves it: the miss path never touches it)."""
    thread = _exec_thread("d")
    op_id = await seed_operation(thread_id=thread)  # PENDING operation
    await seed_approval(thread_id=thread, status="APPROVED")  # claim misses
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={"thread_id": thread, "approved": True, "approved_by": "operator@test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ALREADY_DECIDED"
    assert body["operation_id"] == op_id
    assert body["operation_status"] == "PENDING"  # the operation's truth rides along


async def test_execute_route_reexecute_succeeded_attaches_recorded_attempt(
    api_client, db, seed_approval, seed_operation, seed_attempt
):
    """The +v negative, at the route: re-executing an already-SUCCEEDED
    operation answers ALREADY_DECIDED with the recorded attempt attached and
    NO second handler call (D14 idempotency)."""
    thread = _exec_thread("e")
    op_id = await seed_operation(thread_id=thread, status="SUCCEEDED")
    await seed_approval(thread_id=thread, status="APPROVED")
    await seed_attempt(op_id, thread_id=thread, status="SUCCEEDED", result={"applied": True})
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={"thread_id": thread, "approved": True, "approved_by": "operator@test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ALREADY_DECIDED"
    assert body["operation_status"] == "SUCCEEDED"
    assert body["execution"] is not None
    assert body["execution"]["attempt_no"] == 1
    assert await attempt_count(db, op_id) == 1


async def test_execute_route_not_found_no_approval_row(api_client):
    """No approval row for the thread -> 200 NOT_FOUND (never a 5xx, never
    a resume of a thread that never paused)."""
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={
            "thread_id": "incident-" + "0" * 16 + "-deadbeef",
            "approved": True,
            "approved_by": "operator@test",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "NOT_FOUND"
    assert body["operation_id"] is None


async def test_execute_route_in_progress_live_execution_never_doubled(
    api_client, seed_approval, seed_operation
):
    """A live EXECUTING operation behind a decided approval -> 200
    IN_PROGRESS: no second handler invocation starts (D14's
    idempotency-conflict path)."""
    thread = _exec_thread("i")
    op_id = await seed_operation(thread_id=thread, status="EXECUTING")
    await seed_approval(thread_id=thread, status="APPROVED")
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={"thread_id": thread, "approved": True, "approved_by": "operator@test"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "IN_PROGRESS"
    assert body["operation_id"] == op_id
    assert body["operation_status"] == "EXECUTING"


async def test_execute_route_malformed_body_422_never_5xx(api_client):
    """Schema-invalid bodies -> 422 (Pydantic), never 5xx — the never-5xx
    posture like every other endpoint."""
    for bad in (
        {"approved": True, "approved_by": "operator@test"},  # no thread_id
        {"thread_id": DEFAULT_THREAD, "approved_by": "operator@test"},  # no approved
        {"thread_id": "", "approved": True, "approved_by": "operator@test"},  # empty id
        {"thread_id": DEFAULT_THREAD, "approved": True, "approved_by": ""},  # empty by
    ):
        resp = await api_client.post("/api/v1/execute", json=bad)
        assert resp.status_code == 422, bad


# ---------------------------------------------------------------------------
# Task 5.4e — the CLI surface (design CLI table): every subcommand exits 0 on
# success, 1 on a guarded refusal (the CLI's vocabulary for the endpoint's
# 4xx), 2 on a runtime error; line-oriented output; the module scope pulls
# nothing heavy. The mutation subcommands drive the SAME endpoint cores the
# HTTP surface uses (acknowledge_core/reconcile_core/retry_core); the tests
# go through cli.cmd_* (the exit-code contract) and cli.main (dispatch).
# The commands are sync with internal asyncio.run, so the async tests reach
# them via asyncio.to_thread; the injection seams (settings/llm/http) stand
# in for what main() builds — zero mocks (D12).
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(settings, monkeypatch):
    """Bridge the CLI's cached get_settings() onto the test store: the
    conftest ``settings`` fixture constructs Settings directly (bypassing
    the lru_cache — "lifespan and CLI share one instance"), so the
    main()-dispatch tests point SENTINEL_STATE_DB_PATH at the same file and
    clear the cache BEFORE and AFTER. All Settings fields carry defaults —
    only the DB path needs overriding."""
    monkeypatch.setenv("SENTINEL_STATE_DB_PATH", str(settings.STATE_DB_PATH))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_cli_module_scope_pulls_no_graph_stack():
    """Task 5.4e negative: the CLI's module scope is stdlib-only — the
    graph stack (langgraph/mcp/fastapi/httpx/aiosqlite/pydantic and the
    aiops_sentinel graph-carrying subpackages) is lazy-imported INSIDE the
    command bodies (the cmd_reindex pattern). Checked in a FRESH subprocess:
    this test process has everything imported."""
    code = (
        "import sys; import aiops_sentinel.cli; "
        "heavy = [m for m in sys.modules "
        "if m.split('.')[0] in "
        "('langgraph', 'mcp', 'fastapi', 'httpx', 'aiosqlite', 'pydantic') "
        "or m.startswith(('aiops_sentinel.graph', 'aiops_sentinel.llm', "
        "'aiops_sentinel.store', 'aiops_sentinel.tools', 'aiops_sentinel.rag', "
        "'aiops_sentinel.api'))]; "
        "print(sorted(heavy))"
    )
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root),  # the service root rides sys.path (pytest.ini D11 note)
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "[]"


# --- analyze ---------------------------------------------------------------


async def test_cli_analyze_auto_executes_inline(
    tmp_path, db, settings, http, remote, capsys
):
    """``analyze --file`` happy path: the REAL graph on a real event file —
    the whitelisted low-risk AUTO decision executes inline through the MCP
    server (best-effort ingest lands: incident_id=42), exit 0, the
    line-oriented thread_id + state + incident_id printed."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="flush_cache")
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9,
            citations=[LLMCitation(ref=cid, quote="cache exhausted")],
        )
    )
    event = tmp_path / "event.json"
    event.write_text(json.dumps(REPORTER_BODY))

    code = await asyncio.to_thread(
        cli.cmd_analyze, str(event), settings=settings, llm=llm, http=http
    )

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("thread_id=incident-")
    assert "state=AUTO" in lines
    assert "incident_id=42" in lines
    assert "POST /api/v1/remediation/flush_cache" in remote.paths_called()


async def test_cli_analyze_stamps_received_at_honest_roi(
    tmp_path, db, settings, http, remote
):
    """v3 D1 on the CLI path: the event file carries a WEEK-OLD timestamp.
    The CLI stamps received_at at entry (it builds its own initial state),
    so the ROI write-back on the wire reports honest processing-time
    agent_seconds (seconds) — the v2 basis (the event timestamp) would
    have booked ~604,800s of 'agent time' and a negative time saved."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="flush_cache")
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9,
            citations=[LLMCitation(ref=cid, quote="cache exhausted")],
        )
    )
    event = tmp_path / "event.json"
    event.write_text(json.dumps(REPORTER_BODY))  # timestamp 2026-12-04 — a week old

    code = await asyncio.to_thread(
        cli.cmd_analyze, str(event), settings=settings, llm=llm, http=http
    )
    assert code == 0

    roi_req = next(
        r for r in remote.requests if r.url.path == "/api/v1/incidents/42/roi"
    )
    roi = json.loads(roi_req.content)["roi"]
    assert roi["agent_seconds"] < 60.0  # honest processing time, not the stamp delta
    assert roi["time_saved_minutes"] > 0  # no stamp-driven negative time saved


async def test_cli_analyze_paused_at_approval(
    tmp_path, db, settings, http, remote, capsys
):
    """The APPROVAL_REQUIRED pause through the CLI: exit 0, the state line
    says PAUSED (the thread is NOT terminal), the approval row the gate
    inserted BEFORE the interrupt is readable through the SEED connection
    (committed, WAL — one truth), and the mutation surface untouched."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="reset_pool")
    llm = approval_llm(cid)  # reset_pool 0.9 — high risk regardless
    event = tmp_path / "event.json"
    event.write_text(json.dumps(REPORTER_BODY))

    code = await asyncio.to_thread(
        cli.cmd_analyze, str(event), settings=settings, llm=llm, http=http
    )

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("thread_id=incident-")
    assert lines[1] == "state=PAUSED_APPROVAL_REQUIRED"
    thread_id = lines[0].split("=", 1)[1]
    row = await get_approval(db, thread_id)
    assert row is not None
    assert row["status"] == "PENDING"
    # v3 D3: the gate's pre-interrupt ingest push landed the incident and
    # persisted its id on the row — the paused response reads it from here.
    assert row["incident_id"] == "42"
    assert not any("remediation" in p for p in remote.paths_called())


async def test_cli_analyze_missing_file_exits_1(tmp_path, settings, capsys):
    """A missing/unreadable --file is a guarded refusal (exit 1) — the
    operator's input error, not a runtime crash."""
    code = await asyncio.to_thread(
        cli.cmd_analyze, str(tmp_path / "nope.json"), settings=settings
    )
    assert code == 1
    assert "event file unreadable" in capsys.readouterr().err


async def test_cli_analyze_malformed_body_exits_1(tmp_path, settings, capsys):
    """Bad JSON AND a schema violation are both guarded refusals (exit 1) —
    validation precedes any infrastructure access."""
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json")
    assert (
        await asyncio.to_thread(cli.cmd_analyze, str(bad_json), settings=settings)
        == 1
    )
    assert "malformed event file" in capsys.readouterr().err

    bad_schema = tmp_path / "schema.json"
    bad_schema.write_text(json.dumps({**REPORTER_BODY, "status_code": "abc"}))
    assert (
        await asyncio.to_thread(cli.cmd_analyze, str(bad_schema), settings=settings)
        == 1
    )
    assert "malformed event file" in capsys.readouterr().err


async def test_cli_analyze_bad_timestamp_exits_1(tmp_path, settings, capsys):
    """A malformed timestamp is the derivation's 400 (v1's _validate_iso
    behavior, kept) — a guarded refusal (exit 1); the graph never runs."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({**REPORTER_BODY, "timestamp": "not-a-date"}))
    code = await asyncio.to_thread(cli.cmd_analyze, str(event), settings=settings)
    assert code == 1
    assert "timestamp must be ISO-8601" in capsys.readouterr().err


# --- approvals -------------------------------------------------------------


async def test_cli_approvals_default_lists_pending_only(
    settings, db, seed_approval, capsys
):
    """The queue view: --status PENDING (the default) lists only PENDING
    rows — the filter parses exactly like the endpoint's ?status=."""
    await seed_approval(status="PENDING")
    rejected = "incident-" + "b" * 16 + "-" + "b1b2c3d4"
    await seed_approval(thread_id=rejected, status="REJECTED")

    code = await asyncio.to_thread(cli.cmd_approvals, "PENDING", settings=settings)

    assert code == 0
    out = capsys.readouterr().out
    assert f"thread_id={DEFAULT_THREAD}" in out
    assert "status=PENDING" in out
    assert rejected not in out


async def test_cli_approvals_comma_separated_statuses(
    settings, db, seed_approval, capsys
):
    """The decision-history view's filter (F2): comma-separated statuses —
    the same parsing as ?status=REJECTED,EXPIRED,ACKNOWLEDGED."""
    await seed_approval(status="PENDING")
    rejected = "incident-" + "b" * 16 + "-" + "b1b2c3d4"
    await seed_approval(thread_id=rejected, status="REJECTED")

    code = await asyncio.to_thread(
        cli.cmd_approvals, "REJECTED,PENDING", settings=settings
    )

    assert code == 0
    out = capsys.readouterr().out
    assert DEFAULT_THREAD in out
    assert rejected in out


async def test_cli_approvals_empty_store(settings, capsys):
    """An empty store is a successful listing — 'no approvals', exit 0."""
    code = await asyncio.to_thread(cli.cmd_approvals, "PENDING", settings=settings)
    assert code == 0
    assert capsys.readouterr().out == "no approvals\n"


# --- acknowledge -----------------------------------------------------------


async def test_cli_acknowledge_lands_then_already_decided(
    settings, db, seed_approval, capsys
):
    """The F3 lifecycle through the CLI: the claim lands (ACKNOWLEDGED, the
    row settled as read through the SEED connection — committed, WAL), a
    second acknowledge is ALREADY_DECIDED — still exit 0 (the endpoint
    answers 200 for every valid request)."""
    thread = await seed_approval(status="PENDING")

    code = await asyncio.to_thread(
        cli.cmd_acknowledge, thread, by="operator@test",
        note="handled manually", settings=settings,
    )
    assert code == 0
    assert "status=ACKNOWLEDGED" in capsys.readouterr().out
    row = await get_approval(db, thread)
    assert row["status"] == "ACKNOWLEDGED"
    assert row["approved_by"] == "operator@test"

    code = await asyncio.to_thread(
        cli.cmd_acknowledge, thread, by="operator@test", settings=settings
    )
    assert code == 0
    assert "status=ALREADY_DECIDED" in capsys.readouterr().out


async def test_cli_acknowledge_unknown_thread_exits_0(settings, capsys):
    """NOT_FOUND is a lifecycle outcome, not a guard failure — the endpoint
    answers 200, so the CLI exits 0 and prints the outcome."""
    code = await asyncio.to_thread(
        cli.cmd_acknowledge, "incident-" + "9" * 16 + "-" + "99999999",
        by="operator@test", settings=settings,
    )
    assert code == 0
    assert "status=NOT_FOUND" in capsys.readouterr().out


async def test_cli_acknowledge_expired_pending_marks_expired(
    settings, db, seed_approval, ts, capsys
):
    """A PENDING past TTL: the claim miss settles the row EXPIRED (the same
    guarded marking the execute helper uses) — exit 0, outcome printed."""
    thread = await seed_approval(
        status="PENDING", expires_at=ts(-60), decided_at=None
    )
    code = await asyncio.to_thread(
        cli.cmd_acknowledge, thread, by="operator@test", settings=settings
    )
    assert code == 0
    assert "status=EXPIRED" in capsys.readouterr().out
    row = await get_approval(db, thread)
    assert row["status"] == "EXPIRED"


async def test_cli_acknowledge_invalid_body_exits_1(settings, capsys):
    """An invalid body (empty --by violates min_length) is the endpoint's
    422 equivalent — a guarded refusal, exit 1, no store touched."""
    code = await asyncio.to_thread(
        cli.cmd_acknowledge, DEFAULT_THREAD, by="", settings=settings
    )
    assert code == 1
    assert "refused" in capsys.readouterr().err


# --- reconcile / retry -----------------------------------------------------


async def test_cli_reconcile_applied_settles(
    settings, db, remote, http, seed_approval, seed_operation, seed_attempt, capsys
):
    """The CLI's reconcile — the SAME core the endpoint uses: the counter
    proof (live 9 > frozen baseline 3) settles the UNKNOWN operation
    SUCCEEDED through the CLI's own store connection; the seed connection
    reads the settled row (committed, WAL)."""
    thread = "incident-" + "p" * 16 + "-" + "p1234567"
    op_id = await seed_operation(thread_id=thread, status="UNKNOWN")
    await seed_approval(thread_id=thread)
    await seed_attempt(
        op_id, thread_id=thread, status="FAILED", error="connect refused"
    )
    remote.route(
        "GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=9)
    )

    code = await asyncio.to_thread(
        cli.cmd_reconcile, op_id, settings=settings, http=http
    )

    assert code == 0
    out = capsys.readouterr().out
    assert f"operation_id={op_id}" in out
    assert "verdict=applied" in out
    assert "operation_status=SUCCEEDED" in out
    row = await get_operation(db, op_id)
    assert row["status"] == "SUCCEEDED"
    assert row["settled_at"]


async def test_cli_reconcile_guards_exit_1(
    settings, http, seed_operation, capsys
):
    """Guarded refusals exit 1: unknown id (the core's 404) and a non-UNKNOWN
    status (409 naming the current status) — the CLI's vocabulary for the
    endpoint's 4xx."""
    code = await asyncio.to_thread(
        cli.cmd_reconcile, "op-doesnotexist", settings=settings, http=http
    )
    assert code == 1
    assert "not found" in capsys.readouterr().err

    op_id = await seed_operation()  # PENDING
    code = await asyncio.to_thread(
        cli.cmd_reconcile, op_id, settings=settings, http=http
    )
    assert code == 1
    assert "PENDING" in capsys.readouterr().err


async def test_cli_retry_attempt2_under_same_operation(
    settings, db, remote, http, seed_approval, seed_operation, seed_attempt, capsys
):
    """The CLI's retry — the SAME core the endpoint uses: a FAILED operation
    with an APPROVED authorization re-invokes the frozen action through the
    real handler, landing attempt 2 under the SAME operation and settling
    SUCCEEDED."""
    thread = "incident-" + "y" * 16 + "-" + "y1234567"
    op_id = await seed_operation(thread_id=thread, status="FAILED")
    await seed_approval(thread_id=thread)  # APPROVED — authorizes the retry
    await seed_attempt(
        op_id, thread_id=thread, status="FAILED", error="connect refused"
    )
    arm_execute_routes(remote, action="flush_cache")

    code = await asyncio.to_thread(cli.cmd_retry, op_id, settings=settings, http=http)

    assert code == 0
    out = capsys.readouterr().out
    assert f"operation_id={op_id}" in out
    assert "operation_status=SUCCEEDED" in out
    assert "attempt_no=2" in out
    assert "attempt_status=SUCCEEDED" in out
    assert await attempt_count(db, op_id) == 2


async def test_cli_retry_guards_exit_1(
    settings, http, seed_approval, seed_operation, capsys
):
    """Guarded refusals exit 1: unknown id (404) and an ineligible status
    (PENDING — 409 naming it)."""
    code = await asyncio.to_thread(
        cli.cmd_retry, "op-doesnotexist", settings=settings, http=http
    )
    assert code == 1
    assert "not found" in capsys.readouterr().err

    op_id = await seed_operation()  # PENDING — not eligible
    await seed_approval()
    code = await asyncio.to_thread(cli.cmd_retry, op_id, settings=settings, http=http)
    assert code == 1
    assert "PENDING" in capsys.readouterr().err


# --- main() dispatch + the exit-code contract ------------------------------


def test_cli_main_dispatch_guarded_refusal_exits_1(cli_env, capsys):
    """main()'s dispatch + the guarded-refusal mapping: reconcile on an
    unknown operation -> the core's 404 -> exit 1 (cli_env points the
    cached get_settings() at the test store)."""
    assert cli.main(["reconcile", "--operation", "op-doesnotexist"]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_main_dispatch_analyze_malformed_exits_1(cli_env, tmp_path, capsys):
    """main()'s dispatch on analyze: a malformed event file is a guarded
    refusal (exit 1) — validation precedes any infrastructure access."""
    bad = tmp_path / "event.json"
    bad.write_text("{oops")
    assert cli.main(["analyze", "--file", str(bad)]) == 1
    assert "malformed event file" in capsys.readouterr().err


def test_cli_runtime_failure_exits_2(monkeypatch, tmp_path, capsys):
    """Exit 2: anything unexpected rides main()'s guard — one line, no
    traceback wall. Here: a STATE_DB_PATH whose parent is a FILE, so
    open_store's mkdir fails — an infrastructure failure no command guards."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("SENTINEL_STATE_DB_PATH", str(blocker / "state.sqlite"))
    get_settings.cache_clear()
    try:
        assert cli.main(["approvals"]) == 2
        assert "runtime error" in capsys.readouterr().err
    finally:
        get_settings.cache_clear()