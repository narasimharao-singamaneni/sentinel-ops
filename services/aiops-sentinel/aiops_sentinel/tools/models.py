"""Tool-local Pydantic schemas (Task 4.1, consolidated at Task 5.1).

Task 5.1 consolidated the two schemas the design's Data Structures block
also defines — ``RetrievedChunk`` and ``DryRunPayload`` — into
``graph/state.py`` (the single source); this module RE-EXPORTS them so
every existing importer (registry annotations, handlers, tests) keeps one
definition and no second source of truth. Everything else here is
tool-surface only (wrapper pages, tool input models, tool results).

Contract pins honored here:
- Every tool's RETURN annotation is one of these models — never a bare
  ``dict`` (probe-verified on mcp 2.3.0: a bare dict yields
  ``structured_content=None`` even on success).
- ``query_runbook`` returns a WRAPPER page model, not a bare
  ``list[RetrievedChunk]``: the SDK wraps non-object structured content as
  ``{"result": [...]}`` (MCP spec requires an object at the top level —
  probe-verified), which would break the uniform
  ``model_validate(structured_content)`` consumption pattern. The contract
  table's ``RetrievedChunk[]`` is honored as ``RetrievedChunkPage.chunks``
  (recorded in tasks.md as a contract adjustment).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# Single source (design Data Structures, consolidated at Task 5.1): the two
# tool-facing schemas the graph state also uses live in graph/state.py; this
# module re-exports them so the registry's annotations and every importer
# keep ONE definition — no second source of truth.
from aiops_sentinel.graph.state import DryRunPayload, RetrievedChunk

__all__ = [
    "DryRunPayload",
    "RetrievedChunk",
    "RetrievedChunkPage",
    "IncidentFp",
    "TraceContext",
    "TelemetrySnapshot",
    "RecentIncidents",
    "ExecuteToolResult",
    "GetTraceContextIn",
    "GetServiceTelemetryIn",
    "QueryRunbookIn",
    "ListRecentIncidentsIn",
    "BuildDryRunIn",
    "ExecuteRemediationIn",
]


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class RetrievedChunkPage(BaseModel):
    """query_runbook's return — wrapper page (module docstring: the SDK's
    list-wrap would otherwise hide the chunks under a bare key)."""

    chunks: list[RetrievedChunk] = []


class IncidentFp(BaseModel):
    """One openwindow incident as the tools see it.

    ``fp`` derivation is documented on the producing handler
    (``handlers._incident_fp``) — openwindow's Incident stores no
    fingerprint column (design Interfaces: "openwindow's Incident has no
    thread column (nor a fingerprint column)"), so the fp is derived
    deterministically from the stored identity fields (target_resource +
    root_cause), JSON-encoded under an ``openwindow`` salt that keeps it
    provably distinct from the graph-side canonical fingerprint.
    ``signature`` is the stored ``root_cause`` (the closest stored proxy;
    openwindow has no error_signature column). ``ts`` is the stored
    ``created_at`` as ISO-8601 text.
    """

    fp: str
    service: str
    signature: str
    status: str
    ts: str


class TraceContext(BaseModel):
    """get_trace_context's return — incident-history context only; span
    retrieval is deferred and the ``note`` field says so explicitly (D13)."""

    trace_id: str
    related_incidents: list[IncidentFp] = []
    raw_log_excerpts: list[str] = []
    note: str = "span retrieval deferred (D13): person-api spans are not stored anywhere in the reference stack"


class TelemetrySnapshot(BaseModel):
    """get_service_telemetry's return — pool/cache counters from person-api's
    telemetry endpoints, recent_5xx from openwindow incident history.

    recent_5xx is a PROXY (documented on the handler): the count of
    openwindow incidents created within the last hour — openwindow stores no
    per-request status codes, and each incident represents one 5xx chain in
    this stack.
    """

    service: str
    pool: dict[str, Any]
    cache: dict[str, Any]
    recent_5xx: int


class RecentIncidents(BaseModel):
    """list_recent_incidents' return."""

    incidents: list[IncidentFp] = []


class ExecuteToolResult(BaseModel):
    """execute_remediation's return (design tool contracts).

    ``attempt`` is the attempt-row dict the tool wrote inside its operation
    transaction, merged with the operation's immutable fields (store.
    operations.attempt_record) — the execute node validates it into
    ExecutionRecord and never re-reads the store.
    """

    status: Literal["EXECUTED", "FAILED", "UNKNOWN", "ALREADY_SUCCEEDED"]
    operation_id: str
    operation_status: str
    detail: str
    duration_ms: int
    attempt: dict[str, Any]


# ---------------------------------------------------------------------------
# Input models (Pydantic-validated at the MCP boundary — D6)
# ---------------------------------------------------------------------------


class GetTraceContextIn(BaseModel):
    trace_id: str = Field(min_length=1, max_length=128)


class GetServiceTelemetryIn(BaseModel):
    service: str = Field(min_length=1, max_length=128)


class QueryRunbookIn(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=5, ge=1, le=50)


class ListRecentIncidentsIn(BaseModel):
    window_seconds: int = Field(default=3600, ge=1, le=86400)


class BuildDryRunIn(BaseModel):
    action: Literal["flush_cache", "reset_pool"]
    target: str = Field(min_length=1, max_length=255)


class ExecuteRemediationIn(BaseModel):
    action: Literal["flush_cache", "reset_pool"]
    target: str = Field(min_length=1, max_length=255)
    approval_id: str = Field(min_length=1, max_length=255)