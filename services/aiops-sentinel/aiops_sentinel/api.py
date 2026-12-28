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

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import sys
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from typing import Any, Literal

import aiosqlite
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from mcp.client.client import Client
from pydantic import BaseModel

from aiops_sentinel.approval_sweep import run_approval_sweep
from aiops_sentinel.config import Settings, get_settings
from aiops_sentinel.graph.state import (
    AcknowledgeRequest,
    AcknowledgeResponse,
    AnalyzeRequest,
    AnalyzeResponse,
    ApprovalItem,
    ApprovalSummary,
    Citation,
    DryRunPayload,
    ExecuteRequest,
    ExecuteResponse,
    ExecutionRead,
    ExecutionRecord,
    GraphState,
    IncidentEvent,
    OperationListItem,
    OperationRecord,
    RCAResult,
    RoiReport,
)
from aiops_sentinel.graph.workflow import DURABILITY, compile_graph, make_saver
from aiops_sentinel.llm.client import QwenStructuredLLM
from aiops_sentinel.llm.preflight import ModelNotServed, check_model_served
from aiops_sentinel.rag.index import Fts5Retriever, build_rag_index
from aiops_sentinel.roi import compute_roi
from aiops_sentinel.store.approvals import (
    EXECUTABLE_STATUSES,
    claim_approval,
    expire_pending_approval,
    get_approval,
    list_approvals,
    prune_approvals,
)
from aiops_sentinel.store.db import open_store, parse_utc
from aiops_sentinel.store.operations import (
    attempt_record,
    get_operation,
    get_operation_by_thread,
    last_attempt,
    list_attempts,
    list_execution_rows,
    list_operations_with_summaries,
    prune_attempts,
    prune_checkpoint_threads,
    prune_operations,
    sweep_crash_window,
    transition_operation,
    write_reconcile,
)
from aiops_sentinel.tools.handlers import verdict_not_applied
from aiops_sentinel.tools.mcp_adapter import build_mcp_server
from aiops_sentinel.tools.models import ExecuteRemediationIn
from aiops_sentinel.tools.registry import ToolDeps, ToolError, build_registry


async def _approval_sweep_loop(
    db: aiosqlite.Connection, graph: CompiledStateGraph, interval_seconds: int
) -> None:
    """The periodic approval sweep (approval-expiry-settlement D3). Sleep
    FIRST — the startup pass already ran in lifespan, so a fresh boot does
    not double-sweep. Catch-all per pass: a raising sweep is logged and the
    loop continues — a background task exception must never take the app
    down (design, Risks). CancelledError is BaseException: the sweep's
    per-row guards never swallow it, so shutdown cancellation reaps cleanly.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            counts = await run_approval_sweep(db, graph)
            if any(counts.values()):
                log.info(
                    "approval sweep: %s",
                    ", ".join(f"{k}={v}" for k, v in counts.items()),
                )
        except Exception as exc:  # noqa: BLE001 — the loop outlives any one fault
            log.warning("approval sweep failed (%r) — continuing", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = get_settings()
    # approval-expiry-settlement D3 — the periodic sweep task handle;
    # initialized here so the finally's cancel-and-reap is safe even if
    # boot fails before the task exists.
    sweep_task: asyncio.Task | None = None

    # D1 — fail fast BEFORE serving: an unserved model must never boot into
    # silent fallback-everything mode (the v1 H1 disease).
    try:
        await check_model_served(settings)
    except ModelNotServed as exc:
        print(f"sentinel startup FAILED preflight: {exc}", file=sys.stderr)
        raise

    db = await open_store(settings.STATE_DB_PATH)  # WAL; tables if absent
    app.state.db = db
    app.state.settings = settings
    # v11 M-1 — explicit timeout; the boot validator (config.py) guarantees
    # it sits strictly above TOOL_TIMEOUT_SECONDS, so wait_for's deadline
    # is always the effective one.
    http = httpx.AsyncClient(timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS)
    # The MCP surface resolves deps PER CALL (D6): the server object is
    # built at import, the deps live at request time.
    app.state.tool_deps = ToolDeps(
        db=db,
        settings=settings,
        http=http,
        retriever=Fts5Retriever(db, top_k=settings.RAG_TOP_K),  # D5 (Task 5.2)
    )
    try:
        # D4 rule 5 — strict serde is injected at the SAVER CONSTRUCTOR:
        # the SDK's from_conn_string takes no serde argument and never
        # calls setup(), so the saver is constructed manually and setup()
        # is ours to run (langgraph#8549: adelete_thread never self-setups,
        # so setup MUST precede any prune). No close(): exiting the
        # connection's context IS the shutdown. The in-process Client is
        # opened here too (D6's single invocation path) — safe across
        # request tasks: mcp 2.3.0's in-process dispatch is a direct await
        # chain in the CALLER's task (DirectDispatcher), no cross-task
        # handoff. The session manager's task group must be RUNNING while
        # the app serves — Mount disables sub-app lifespan, so this run()
        # is the line everyone forgets. streamable_http_app() already ran
        # at import, so the lazy property resolves (test_tools_mcp's
        # startup-order guard pins that).
        async with (
            aiosqlite.connect(str(settings.STATE_DB_PATH)) as saver_conn,
            Client(mcp_server, raise_exceptions=True) as mcp_client,
            mcp_server.session_manager.run(),
        ):
            saver = make_saver(saver_conn)
            await saver.setup()

            # Retention prunes (D9/D4). Literal reading: an aged PENDING
            # approval row prunes too (D4's PENDING protection covers the
            # checkpoint THREAD, not the row); unsettled operations never
            # prune (settled_at-keyed — an unproven action stays visible).
            await prune_approvals(db, retention_days=settings.EXECUTION_RETENTION_DAYS)
            await prune_attempts(db, retention_days=settings.EXECUTION_RETENTION_DAYS)
            await prune_operations(db, retention_days=settings.EXECUTION_RETENTION_DAYS)
            await prune_checkpoint_threads(
                db, saver, days=settings.THREAD_RETENTION_DAYS
            )

            # D14 — operations left EXECUTING at boot (crash mid-side-
            # effect) -> UNKNOWN; STARTED attempts -> UNKNOWN. Resolved via
            # reconciliation, never blind-retried.
            ops, attempts = await sweep_crash_window(db)
            if ops or attempts:
                print(
                    f"sentinel startup: swept crash window "
                    f"({ops} operations, {attempts} attempts -> UNKNOWN)",
                    file=sys.stderr,
                )

            # D5 (Task 5.2) — best-effort per source: runbooks always
            # index; a failed source degrades with a warning (visible via
            # /health's rag_index_by_source), never blocks startup. Wrapped
            # so even a DB hiccup here cannot take the app down.
            try:
                await build_rag_index(db, settings)
            except Exception as exc:
                print(
                    f"sentinel startup: RAG index build failed (degraded): {exc}",
                    file=sys.stderr,
                )

            # The graph (5.3) — compile_graph is the stub-injection seam
            # (D12): tests pass a stub LLM/retriever/client here. The
            # endpoint that drives it lands in 5.4.
            app.state.graph = compile_graph(
                db,
                QwenStructuredLLM(settings),
                Fts5Retriever(db, top_k=settings.RAG_TOP_K),
                mcp_client,
                saver,
                http=http,
                settings=settings,
            )

            # approval-expiry-settlement D3 — startup pass: a restart
            # settles the parked backlog INSTANTLY (the periodic timer only
            # bounds in-life latency, never recovery). Never blocks boot:
            # a raising sweep is logged and serving continues — same
            # posture as the RAG index build above.
            try:
                counts = await run_approval_sweep(db, app.state.graph)
                if any(counts.values()):
                    print(
                        "sentinel startup: approval sweep "
                        f"({counts['settled']} settled, {counts['resumed']} resumed, "
                        f"{counts['skipped']} skipped, {counts['failed']} failed)",
                        file=sys.stderr,
                    )
            except Exception as exc:
                print(
                    f"sentinel startup: approval sweep failed (degraded): {exc}",
                    file=sys.stderr,
                )

            # The periodic task (D3): <= 0 disables it — the startup pass
            # above still ran. Cancelled BEFORE the saver connection closes
            # (below), so an in-flight resume can never run under a closed
            # connection on the normal shutdown path.
            if settings.APPROVAL_SWEEP_INTERVAL_SECONDS > 0:
                sweep_task = asyncio.create_task(
                    _approval_sweep_loop(
                        db, app.state.graph, settings.APPROVAL_SWEEP_INTERVAL_SECONDS
                    )
                )
            yield
            if sweep_task is not None:
                sweep_task.cancel()
                with suppress(asyncio.CancelledError):
                    await sweep_task
    finally:
        # Idempotent guard for the exception path (yield raised -> the
        # cancel above never ran): cancel + reap before the store closes.
        # A second cancel of a done/cancelled task is a no-op.
        if sweep_task is not None:
            sweep_task.cancel()
            with suppress(asyncio.CancelledError):
                await sweep_task
        await http.aclose()
        await db.close()


app = FastAPI(
    title="AI Ops Sentinel",
    version="2.0.0",
    description="LangGraph stateful RCA engine with HITL approvals and MCP tools.",
    lifespan=lifespan,
)

log = logging.getLogger("aiops_sentinel.api")


@app.exception_handler(Exception)
async def unhandled_fault_handler(
    request: Request, exc: Exception
) -> JSONResponse:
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

    Starlette's ServerErrorMiddleware re-raises after sending this
    response (by design — the server observes the fault); uvicorn handles
    that as usual. The contract is the caller's: a structured 500, never
    a bare traceback."""
    request_id = uuid.uuid4().hex
    log.error(
        "unhandled fault on %s %s (request_id=%s)",
        request.method,
        request.url.path,
        request_id,
        exc_info=exc,
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "internal error — see server log",
            "request_id": request_id,
        },
    )


def require_control_token(request: Request) -> None:
    """v4 D1/D2 — the control-plane trust boundary, one dependency gating
    every mutator route (analyze, the approval execute/acknowledge routes,
    operation reconcile/retry). The shared secret (``CONTROL_TOKEN`` <-
    env ``SENTINEL_CONTROL_TOKEN``) rides ``Authorization: Bearer <token>``.

    Fail-closed and visible: an unconfigured server answers **503** naming
    the missing env var — a misconfiguration must never masquerade as a
    caller problem (a silent 401 would); a missing or mismatched credential
    answers **401**. The comparison is constant-time over UTF-8 bytes:
    ``hmac.compare_digest`` raises TypeError on non-ASCII ``str`` (which
    would 500 — the never-5xx posture forbids it), so both sides encode.
    Read-only GETs never consult the token. Route-level (not per-signature)
    so the check runs BEFORE body validation — an unauthenticated caller
    never learns the schema."""
    settings: Settings = request.app.state.settings
    configured = settings.CONTROL_TOKEN
    if not configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "control plane unconfigured: SENTINEL_CONTROL_TOKEN is not "
                "set on this server — mutators fail closed"
            ),
        )
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise HTTPException(
            status_code=401,
            detail="missing or malformed Authorization: Bearer credential",
        )
    if not hmac.compare_digest(presented.encode("utf-8"), configured.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid control token")


@app.get("/health")
async def health(request: Request) -> dict:
    """Extended health (task 3.4 contract). Flags flip as their tasks land:
    graph (5.3/5.4), mcp_mounted (4.2 — live), rag_* (5.2 — live, D5)."""
    settings: Settings = request.app.state.settings
    db: aiosqlite.Connection = request.app.state.db

    async def _count(sql: str) -> int:
        async with db.execute(sql) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    pending_approvals = await _count(
        "SELECT COUNT(*) FROM approval_requests WHERE status = 'PENDING'"
    )
    operations_unknown = await _count(
        "SELECT COUNT(*) FROM operations WHERE status = 'UNKNOWN'"
    )
    rag_chunks = await _count("SELECT COUNT(*) FROM rag_chunks")
    # D5: degradation stays visible here, not just in the startup log —
    # a source that failed at build time is absent from this map.
    rag_index_by_source: dict[str, int] = {}
    async with db.execute(
        "SELECT source_kind, COUNT(*) FROM rag_docs GROUP BY source_kind"
    ) as cur:
        for row in await cur.fetchall():
            rag_index_by_source[row[0]] = int(row[1])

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


# ---------------------------------------------------------------------------
# RAG (D5, Task 5.2)
# ---------------------------------------------------------------------------


class RagReindexResponse(BaseModel):
    """POST /api/v1/rag/reindex return — a FORCED wholesale rebuild.
    Best-effort per source: a failed source surfaces in ``sources_failed``
    instead of an error status (a degraded corpus is never a 5xx)."""

    docs: int
    chunks: int
    sources_failed: list[str] = []


@app.post("/api/v1/rag/reindex", response_model=RagReindexResponse)
async def rag_reindex(request: Request) -> RagReindexResponse:
    settings: Settings = request.app.state.settings
    db: aiosqlite.Connection = request.app.state.db
    report = await build_rag_index(db, settings, force=True)
    return RagReindexResponse(**report)


# ---------------------------------------------------------------------------
# Read endpoints (Task 5.4a) — executions / operations / approvals
# ---------------------------------------------------------------------------
#
# Pure row->schema mapping: no graph, no LLM, no mutation. The envelopes are
# named-key ({"executions": [...]} is v1's FROZEN shape; the two new list
# endpoints follow the same posture so a future metadata field rides along
# without breaking consumers). Row mapping lives here (endpoint shape is an
# API concern); every query lives in the store modules.


def _status_tuple(raw: str | None) -> tuple[str, ...] | None:
    """``?status=`` comma-separated list -> tuple, or None (every row)."""
    if raw is None:
        return None
    parts = tuple(s.strip() for s in raw.split(",") if s.strip())
    return parts or None


def _approval_status_tuple(raw: str | None) -> tuple[str, ...]:
    """The approvals list defaults to PENDING (the queue view); an empty
    explicit list ALSO defaults — ``?status=`` must never mean "every row"
    (the decision-history view polls explicit terminal statuses)."""
    if raw is None:
        return ("PENDING",)
    parts = tuple(s.strip() for s in raw.split(",") if s.strip())
    return parts or ("PENDING",)


def _execution_read(row: dict) -> ExecutionRead:
    """One ``execution_attempts JOIN operations`` row -> ExecutionRead.

    The v1 field set is FROZEN (certify contract): ``incident_id`` <-
    incident_fp, ``status`` <- the attempt-level status, ``timestamp`` <-
    started_at, ``dry_run`` is always False (v2 executes for real; v1's
    dry_run was always true). The frozen contract is the FIELD SET — every
    other key is additive (v2 evidence + D14 linkage), asserted in
    test_api_contract."""
    return ExecutionRead(
        incident_id=row["incident_fp"],
        status=row["status"],
        timestamp=row["started_at"],
        dry_run=False,
        execution_id=row["attempt_id"],
        thread_id=row["thread_id"],
        mode=row["mode"],
        model=row["model"],
        trace_id=row["trace_id"],
        operation_id=row["operation_id"],
        attempt_no=row["attempt_no"],
        request_id=row["request_id"],
        action=row["action"],
        target=row["target"],
        duration_ms=row["duration_ms"],
    )


class ExecutionsResponse(BaseModel):
    """GET /api/v1/executions envelope — v1's shape frozen ({"executions":
    [...]}). The row set narrows semantically to actual handler
    invocations (D14); the envelope does not change."""

    executions: list[ExecutionRead]


@app.get("/api/v1/executions", response_model=ExecutionsResponse)
async def list_executions(
    request: Request,
    status: str | None = None,
    since: str | None = None,
    operation_id: str | None = None,
) -> ExecutionsResponse:
    db: aiosqlite.Connection = request.app.state.db
    rows = await list_execution_rows(
        db, status=status, since=since, operation_id=operation_id
    )
    return ExecutionsResponse(executions=[_execution_read(r) for r in rows])


def _operation_record_fields(row: dict) -> dict:
    """Operation row -> OperationRecord constructor kwargs. The JSON
    columns parse here (dry_run_json/evidence_json/reconcile_json); the
    ISO timestamps hand off to pydantic. dry_run_json is a valid
    DryRunPayload by construction (the gate freezes state.dry_run;
    MANUAL_REVIEW never creates an operation) — a corrupt row fails loudly
    here rather than hiding behind a fallback."""
    return {
        "operation_id": row["operation_id"],
        "idempotency_key": row["idempotency_key"],
        "thread_id": row["thread_id"],
        "incident_fp": row["incident_fp"],
        "service": row["service"],
        "action": row["action"],
        "target": row["target"],
        "risk_class": row["risk_class"],
        "dry_run": DryRunPayload.model_validate(json.loads(row["dry_run_json"])),
        "model": row["model"],
        "approval_ref": row["approval_ref"],
        "evidence": (
            json.loads(row["evidence_json"]) if row["evidence_json"] else {}
        ),
        "status": row["status"],
        "trace_id": row["trace_id"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "settled_at": row["settled_at"],
        "reconcile": (
            json.loads(row["reconcile_json"]) if row["reconcile_json"] else None
        ),
        "reconciled_at": row["reconciled_at"],
    }


class OperationsResponse(BaseModel):
    """GET /api/v1/operations envelope — OperationRecord[] with the
    attempt summary (design, Interfaces)."""

    operations: list[OperationListItem]


@app.get("/api/v1/operations", response_model=OperationsResponse)
async def list_operations_endpoint(
    request: Request, status: str | None = None
) -> OperationsResponse:
    db: aiosqlite.Connection = request.app.state.db
    rows = await list_operations_with_summaries(
        db, statuses=_status_tuple(status)
    )
    return OperationsResponse(
        operations=[
            OperationListItem(
                **_operation_record_fields(r),
                attempt_count=r["attempt_count"],
                mode=r["approval_mode"],
            )
            for r in rows
        ]
    )


class OperationDetailResponse(BaseModel):
    """GET /api/v1/operations/{operation_id} — the operation (reconcile
    fields ride on OperationRecord) + the full attempt list, oldest
    first."""

    operation: OperationRecord
    attempts: list[ExecutionRecord]


@app.get(
    "/api/v1/operations/{operation_id}", response_model=OperationDetailResponse
)
async def get_operation_detail(
    request: Request, operation_id: str
) -> OperationDetailResponse:
    db: aiosqlite.Connection = request.app.state.db
    row = await get_operation(db, operation_id)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"operation {operation_id!r} not found"
        )
    attempts = await list_attempts(db, operation_id)
    return OperationDetailResponse(
        operation=OperationRecord(**_operation_record_fields(row)),
        attempts=[
            ExecutionRecord.model_validate(attempt_record(row, a))
            for a in attempts
        ],
    )


def _fallback_dry_run(row: dict) -> DryRunPayload:
    """Defensive DryRunPayload for a corrupt/absent operation row: the
    gate writes the operation BEFORE the approval row, so an approval
    without a usable operation is a can't-happen path — but the queue must
    never 5xx on row corruption, so the item degrades to the approval
    row's own fields instead."""
    return DryRunPayload(
        action=row["action"],
        target=row["target"],
        preview={},
        reversible=False,
        approval_id=row["thread_id"],
    )


async def _compose_approval_items(
    db: aiosqlite.Connection, rows: list[dict]
) -> list[ApprovalItem]:
    """Approval rows -> ApprovalItem, composed from the ROW alone (no
    checkpoint access — the gate freezes everything the queue renders into
    the row + its operation):

    - ``dry_run`` + ``citations``/``rca_summary`` <- the operation row
      (keyed by the SAME thread_id — the gate writes both; one read per
      approval row, the queue is a handful of rows, not a firehose).
    - ``runbook_risk_hint`` <- the cited chunk's rag_chunks.meta_json
      ``risk_class`` (first non-None in citation order; None when absent —
      one batched query for every cited chunk across all rows).
    """
    parsed: list[tuple[dict, dict | None, list[Citation], str]] = []
    chunk_refs: set[str] = set()
    for row in rows:
        op = await get_operation_by_thread(db, row["thread_id"])
        evidence = (
            json.loads(op["evidence_json"])
            if op is not None and op["evidence_json"]
            else {}
        )
        citations = [Citation.model_validate(c) for c in evidence.get("citations", [])]
        chunk_refs.update(c.ref for c in citations if c.kind == "chunk")
        parsed.append((row, op, citations, evidence.get("rca_summary", "")))

    meta_by_chunk: dict[str, dict] = {}
    if chunk_refs:
        placeholders = ",".join("?" for _ in chunk_refs)
        async with db.execute(
            "SELECT chunk_id, meta_json FROM rag_chunks "
            f"WHERE chunk_id IN ({placeholders})",
            tuple(chunk_refs),
        ) as cur:
            for r in await cur.fetchall():
                meta_by_chunk[r["chunk_id"]] = (
                    json.loads(r["meta_json"]) if r["meta_json"] else {}
                )

    items: list[ApprovalItem] = []
    for row, op, citations, rca_summary in parsed:
        dry_run: DryRunPayload
        if op is not None:
            try:
                dry_run = DryRunPayload.model_validate(
                    json.loads(op["dry_run_json"])
                )
            except ValueError:  # json decode OR pydantic validation
                dry_run = _fallback_dry_run(row)
        else:
            dry_run = _fallback_dry_run(row)
        hint: str | None = None
        for c in citations:
            if c.kind != "chunk":
                continue
            risk = meta_by_chunk.get(c.ref, {}).get("risk_class")
            if isinstance(risk, str) and risk:
                hint = risk
                break
        items.append(
            ApprovalItem(
                thread_id=row["thread_id"],
                service=row["service"],
                action=row["action"],
                risk_class=row["risk_class"],
                confidence=row["confidence"],
                rca_summary=rca_summary,
                citations=citations,
                dry_run=dry_run,
                runbook_risk_hint=hint,
                expires_at=row["expires_at"],
                created_at=row["created_at"],
                status=row["status"],
                decided_at=row["decided_at"],
                approved_by=row["approved_by"],
                note=row["note"],
            )
        )
    return items


class ApprovalsResponse(BaseModel):
    """GET /api/v1/approvals envelope — ApprovalItem[] ordered by
    created_at asc (the queue view; the decision-history view polls the
    same endpoint with explicit terminal statuses)."""

    approvals: list[ApprovalItem]


@app.get("/api/v1/approvals", response_model=ApprovalsResponse)
async def list_approvals_endpoint(
    request: Request, status: str | None = None
) -> ApprovalsResponse:
    db: aiosqlite.Connection = request.app.state.db
    rows = await list_approvals(db, statuses=_approval_status_tuple(status))
    return ApprovalsResponse(approvals=await _compose_approval_items(db, rows))


# ---------------------------------------------------------------------------
# POST /api/v1/analyze (Task 5.4b) — the graph's ONLY entry point
# ---------------------------------------------------------------------------
#
# The wire shape (AnalyzeRequest) is byte-compatible with the reporter's
# _build_event; the derivation is v1's normalizer behavior (app/normalizer.py
# at git HEAD), kept here because IncidentEvent's required fields (signature,
# timestamp) do not exist on the wire. Never-5xx posture (D7): schema-invalid
# body -> 422 (FastAPI), malformed timestamp -> 400 (v1's _validate_iso),
# every LLM failure rides the graph's fallback path — the handler never
# raises for content. The v1 envelope is REPLACED, not preserved: the sole
# consumer (person-api's fire-and-forget reporter) reads the status code and
# never the body (AnalyzeResponse docstring).


def _derive_incident(req: AnalyzeRequest) -> IncidentEvent:
    """AnalyzeRequest -> IncidentEvent — v1's normalizer behavior, kept.

    Timestamp: malformed -> 400 (v1's _validate_iso); absent/blank -> now
    (v1's _to_epoch default). Normalized to UTC (naive -> assume UTC,
    offset-bearing -> convert): incident.timestamp never lands in a
    sentinel TEXT column (store timestamps come from utc_now_text() at
    write time), so no store-format re-serialization is needed. trace_id:
    absent/blank -> synthetic (v1's SYNTHETIC_TRACE_PREFIX — the prefix IS
    the synthetic-origin record). error_detail -> signature + error_type:
    the exception name is the text before the first ':' (absent/blank
    detail, or an empty prefix, -> "unknown"); a FastAPI-style JSON body
    ({"detail": "..."} — every HTTPException 5xx, e.g. the concurrency
    limiter's rejections) is unwrapped BEFORE the split, because the raw
    body's first ':' sits inside {"detail": and would derive the garbage
    signature {"detail", silently defeating RAG recall (the retrieval
    query is built from the signature — certify run 6). raw_log keeps the
    FULL body as honest evidence. raw_log: v1's exact
    f-string shape, capped at the v2 schema's 8000 (v1 capped at 5000;
    the design's "8KB cap" is the schema cap, design Data Structures)."""
    raw_ts = (req.timestamp or "").strip()
    if raw_ts:
        try:
            moment = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(
                status_code=400, detail="timestamp must be ISO-8601"
            ) from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)  # naive -> UTC (v1)
        moment = moment.astimezone(timezone.utc)
    else:
        moment = datetime.now(timezone.utc)

    trace_id = (req.trace_id or "").strip()
    if not trace_id:
        trace_id = f"synthetic-{uuid.uuid4().hex}"

    # v1's falsy-tolerance: an empty service normalizes to the default.
    service = req.service or "person-api"

    detail = req.error_detail or ""

    # FastAPI-style JSON body unwrap: every HTTPException 5xx (and the
    # concurrency limiter's rejections) serialize as {"detail": "..."}.
    # The raw body's first ':' sits inside {"detail": — splitting it would
    # derive the garbage signature {"detail", which silently defeats RAG
    # recall (retrieval is built from the signature; certify run 6). Unwrap
    # a JSON object whose "detail" is a non-empty string BEFORE derivation;
    # anything else (non-JSON, non-object, non-string/blank detail) falls
    # through to v1's colon split unchanged. raw_log keeps the FULL body.
    effective = detail
    stripped = detail.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            inner = parsed.get("detail")
            if isinstance(inner, str) and inner.strip():
                effective = inner.strip()

    if ":" in effective:
        signature = effective.split(":", 1)[0].strip() or "unknown"
        error_type: str | None = signature if signature != "unknown" else None
    else:
        signature = effective.strip() or "unknown"
        error_type = None

    endpoint = req.path
    # Canonical fingerprint (state.py:46 / operations schema): the salted
    # openwindow derivation (handlers._incident_fp) is a DIFFERENT function
    # and must never be conflated with this one (correlate's grouping note).
    fingerprint = hashlib.sha256(
        f"{service}|{signature}|{endpoint or ''}".encode()
    ).hexdigest()[:16]

    # v1's exact raw_log shape (method/path coerced like v1's str(... or ""));
    # status_code/request_id render raw — v1 inserted them un-coerced.
    raw_log = (
        f"service={service} {req.method or ''} {req.path or ''} "
        f"status={req.status_code} request_id={req.request_id} "
        f"trace_id={trace_id} :: {detail}"
    )[:8000]

    return IncidentEvent(
        service=service,
        endpoint=endpoint,
        error_signature=signature,
        error_type=error_type,
        timestamp=moment,
        trace_id=trace_id,
        request_id=req.request_id,
        raw_log=raw_log,
        fingerprint=fingerprint,
    )


def _thread_id_for(fingerprint: str) -> str:
    """D4 rule 2's scheme: incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]}
    — sha256 OF the fingerprint string (design D4 hard rule 2), unique per
    incident instance, human-traceable."""
    fp_digest = hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
    return f"incident-{fp_digest}-{uuid.uuid4().hex[:8]}"


@app.post(
    "/api/v1/analyze",
    response_model=AnalyzeResponse,
    dependencies=[Depends(require_control_token)],
)
async def analyze_endpoint(request: Request, body: AnalyzeRequest) -> AnalyzeResponse:
    """Drive the compiled graph once and compose the response.

    Terminal result (AUTO inline-executed, or MANUAL_REVIEW): policy/roi
    keys are structural (the gate always returns policy; finalize always
    returns roi). Paused result (APPROVAL_REQUIRED — the only mode that
    interrupts): policy/operation_id/approval/execution/roi keys are ABSENT
    (the gate's update never landed); the approval row is guaranteed present
    (the gate inserts it BEFORE the interrupt, D4 rule 1), so the response
    reads expires_at from the row — the same source the interrupt payload
    reads (one truth). The paused ``roi`` is PROVISIONAL: finalize owns the
    authoritative report + checked write-back after resume; compute_roi
    never writes (policy is None here -> approval_wait 0.0, verified)."""
    db: aiosqlite.Connection = request.app.state.db

    # Derivation first: a malformed timestamp 400s without touching the
    # graph (input validation precedes infrastructure access).
    incident = _derive_incident(body)
    thread_id = _thread_id_for(incident.fingerprint)
    graph = request.app.state.graph

    result = await graph.ainvoke(
        {
            "thread_id": thread_id,
            "incident": incident.model_dump(mode="json"),
            # v3 D1 — stamp the server clock at analyze entry: the basis
            # of ROI's agent_seconds. Explicit here (not left to the
            # GraphState factory) so the measurement is the REQUEST's
            # arrival, even if a future refactor defers construction.
            "received_at": datetime.now(timezone.utc),
        },
        config={"configurable": {"thread_id": thread_id}},
        durability=DURABILITY,  # the module constant, never retyped (D4)
    )

    rca = RCAResult.model_validate(result["rca"])
    dry_run = (
        DryRunPayload.model_validate(result["dry_run"])
        if result.get("dry_run")
        else None
    )
    incident_id = result.get("incident_id")
    degraded = bool(result.get("degraded", False))

    if "__interrupt__" in result:
        # Paused at the gate's APPROVAL_REQUIRED branch. The row is
        # guaranteed present (just inserted, or pre-existing from a prior
        # gate execution on this thread — insert-if-absent never mutates).
        row = await get_approval(db, thread_id)
        expires_at = parse_utc(row["expires_at"]) if row and row["expires_at"] else None
        # v3 D3 — the gate's pre-interrupt ingest push persisted its id on
        # the row; the gate's update never landed (interrupted), so the
        # row is the read source here. None when the push failed or the
        # row predates the push (best-effort — visibility degrades, the
        # analysis never does).
        incident_id = row["incident_id"] if row else None
        roi = await compute_roi(db, GraphState.model_validate(result))
        return AnalyzeResponse(
            analysis_id=thread_id,
            incident_id=incident_id,
            root_cause=rca.root_cause,
            confidence=rca.confidence,
            reasoning=rca.reasoning,
            citations=rca.evidence_citations,
            recommended_action=rca.dry_run_action,
            dry_run=dry_run,
            policy_mode="APPROVAL_REQUIRED",
            approval=ApprovalSummary(required=True, expires_at=expires_at),
            execution=None,
            fallback=rca.fallback,
            fallback_reason=rca.fallback_reason,
            roi=roi,
            degraded=degraded,
        )

    # Terminal: AUTO (execution non-null unless the execute node degraded)
    # or MANUAL_REVIEW (no execution, no operation). approval stays None:
    # APPROVAL_REQUIRED never reaches terminal through THIS endpoint — it
    # pauses above; the resume path is /api/v1/execute (5.4c/5.5).
    return AnalyzeResponse(
        analysis_id=thread_id,
        incident_id=incident_id,
        root_cause=rca.root_cause,
        confidence=rca.confidence,
        reasoning=rca.reasoning,
        citations=rca.evidence_citations,
        recommended_action=rca.dry_run_action,
        dry_run=dry_run,
        policy_mode=result["policy"]["mode"],
        approval=None,
        execution=(
            ExecutionRecord.model_validate(result["execution"])
            if result.get("execution")
            else None
        ),
        fallback=rca.fallback,
        fallback_reason=rca.fallback_reason,
        roi=RoiReport.model_validate(result["roi"]),
        degraded=degraded,
    )


# ---------------------------------------------------------------------------
# Mutations (Tasks 5.4c/5.4d) — reconcile + retry (the ONLY D14
# reconciliation triggers, operator-driven: no timer, no automatic retry
# ever), the acknowledge claim (Task 5.4d — the narrower third-terminal
# writer), and the six-outcome execute composition helper. The helper has
# NO route: Task 5.5 wires POST /api/v1/execute to it — wiring the route
# here would land 5.5's breaking flip ahead of openwindow's approval-queue
# retirement.
# ---------------------------------------------------------------------------


class ReconcileResponse(BaseModel):
    """POST /api/v1/operations/{operation_id}/reconcile response (design,
    Interfaces): the updated operation, the verdict in the endpoint's
    vocabulary, the evidence the target's own state produced, and when."""

    operation: OperationRecord
    verdict: Literal["applied", "not_applied", "unknown"]
    evidence: dict[str, Any]
    reconciled_at: datetime


async def reconcile_core(
    db: aiosqlite.Connection, deps: ToolDeps, operation_id: str
) -> ReconcileResponse:
    """D14 operator trigger — runs the mutating tool's declared reconcile
    handler against the authoritative target and records the verdict
    through guarded transitions:

    - ``applied=True`` -> operation UNKNOWN -> SUCCEEDED (settled,
      evidence recorded) — the ONLY path out of UNKNOWN.
    - ``applied=False`` -> stays UNKNOWN but becomes retry-eligible
      (the verdict is stored on the row).
    - ``applied=None`` (target unreachable, state uninterpretable, or no
      declared handler for the action) -> stays UNKNOWN; the dashboard
      flag stands.

    Guards: unknown id -> 404; operation not in UNKNOWN -> 409 with the
    current status (terminal rows are never resurrected — D14's
    guarded-transition philosophy).

    The HTTP endpoint and the CLI's ``reconcile`` subcommand share this
    core (Task 5.4e) — one source of truth for the guarded transitions."""
    row = await get_operation(db, operation_id)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"operation {operation_id!r} not found"
        )
    if row["status"] != "UNKNOWN":
        raise HTTPException(
            status_code=409,
            detail=(
                f"operation {operation_id!r} is {row['status']} — only "
                "UNKNOWN operations reconcile (terminal rows are never "
                "resurrected, D14)"
            ),
        )
    handler = build_registry()["execute_remediation"].reconcile.get(row["action"])
    if handler is None:
        verdict: dict[str, Any] = {
            "applied": None,
            "evidence": {
                "reason": f"action {row['action']!r} declares no reconcile "
                "handler — verdict undecidable, dashboard flag stands",
            },
        }
    else:
        verdict = await handler(row, deps)
    await write_reconcile(db, operation_id, verdict=verdict)
    if verdict.get("applied") is True:
        await transition_operation(
            db, operation_id, to_status="SUCCEEDED", from_statuses=("UNKNOWN",)
        )
    # Re-read: the authoritative post-transition row (a lost guarded
    # transition — a concurrent writer — surfaces the CURRENT status,
    # never the assumed one). The re-read cannot miss a row that exists;
    # the fallback is a can't-happen guard, not a code path.
    settled = await get_operation(db, operation_id) or row
    applied = verdict.get("applied")
    return ReconcileResponse(
        operation=OperationRecord(**_operation_record_fields(settled)),
        verdict=(
            "applied"
            if applied is True
            else ("not_applied" if applied is False else "unknown")
        ),
        evidence=verdict.get("evidence") or {},
        reconciled_at=parse_utc(settled["reconciled_at"]),
    )


@app.post(
    "/api/v1/operations/{operation_id}/reconcile",
    response_model=ReconcileResponse,
    dependencies=[Depends(require_control_token)],
)
async def reconcile_operation(
    request: Request, operation_id: str
) -> ReconcileResponse:
    """D14 operator trigger — the HTTP surface of :func:`reconcile_core`
    (the CLI's ``reconcile`` subcommand shares the same core)."""
    return await reconcile_core(
        request.app.state.db, request.app.state.tool_deps, operation_id
    )


class RetryResponse(BaseModel):
    """POST /api/v1/operations/{operation_id}/retry response (design,
    Interfaces): the updated operation + the NEW attempt. The attempt's
    outcome lives in ``operation.status`` — a retry that fails again is a
    200 with the updated record, not an error."""

    operation: OperationRecord
    attempt: ExecutionRecord


async def retry_core(
    db: aiosqlite.Connection, deps: ToolDeps, operation_id: str
) -> RetryResponse:
    """D14 operator trigger — re-invokes the FROZEN action through the
    same in-process tool handler (single invocation path, D6), writing
    attempt N+1 under the SAME operation. Store-level re-invocation, NOT
    a graph resume: the thread of a settled operation has already
    terminated.

    Guards (checked HERE, so a refused retry never reaches the handler):
    status FAILED, or UNKNOWN WITH a stored ``not_applied`` verdict; plus
    the authorization check — ``approval_ref`` must point at an
    ``approval_requests`` row in APPROVED/AUTO_APPROVED. The approval TTL
    does NOT gate retries: the operation record authorizes the retry, not
    the approval window (D14). Unknown id -> 404; guard violation -> 409
    with the reason.

    The HTTP endpoint and the CLI's ``retry`` subcommand share this core
    (Task 5.4e) — one source of truth for the guards and the
    re-invocation."""
    row = await get_operation(db, operation_id)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"operation {operation_id!r} not found"
        )
    eligible = row["status"] == "FAILED" or (
        row["status"] == "UNKNOWN"
        and verdict_not_applied(row["reconcile_json"])
    )
    if not eligible:
        raise HTTPException(
            status_code=409,
            detail=(
                f"operation {operation_id!r} is {row['status']} — retry is "
                "eligible only as FAILED, or UNKNOWN with a stored "
                "not_applied reconciliation verdict (never a blind retry)"
            ),
        )
    approval = await get_approval(db, row["approval_ref"])
    if approval is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"operation {operation_id!r} authorization failed: approval "
                f"row {row['approval_ref']!r} not found"
            ),
        )
    if approval["status"] not in EXECUTABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"operation {operation_id!r} authorization failed: approval "
                f"{row['approval_ref']!r} is {approval['status']}, not one "
                "of APPROVED/AUTO_APPROVED"
            ),
        )
    # The handler re-validates everything server-side (D4 rule 4) and runs
    # the full D14 transaction — write-ahead EXECUTING from
    # (PENDING, FAILED, UNKNOWN), open_attempt (max+1), the timeout-wrapped
    # side effect, finish + guarded settle. A lost guarded transition
    # (concurrent writer between guard and write-ahead) is a conflict, not
    # a crash.
    try:
        result = await build_registry()["execute_remediation"].handler(
            ExecuteRemediationIn(
                action=row["action"],
                target=row["target"],
                approval_id=row["approval_ref"],
            ),
            deps,
        )
    except ToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    op_row = await get_operation(db, operation_id) or row
    return RetryResponse(
        operation=OperationRecord(**_operation_record_fields(op_row)),
        attempt=ExecutionRecord.model_validate(result.attempt),
    )


@app.post(
    "/api/v1/operations/{operation_id}/retry",
    response_model=RetryResponse,
    dependencies=[Depends(require_control_token)],
)
async def retry_operation(request: Request, operation_id: str) -> RetryResponse:
    """D14 operator trigger — the HTTP surface of :func:`retry_core` (the
    CLI's ``retry`` subcommand shares the same core)."""
    return await retry_core(
        request.app.state.db, request.app.state.tool_deps, operation_id
    )


async def acknowledge_core(
    db: aiosqlite.Connection, thread_id: str, body: AcknowledgeRequest
) -> AcknowledgeResponse:
    """Task 5.4d (review round F3) — records that the operator handled the
    incident manually ("already fixed / not worth it") WITHOUT approving
    execution: the same guarded conditional claim as the execute endpoint,
    but the narrower third-terminal writer (D9) — it can only move a row to
    ACKNOWLEDGED and has no execution semantics.

    Claim landing: ``decided_at``/``approved_by``/``note`` written, and the
    operation (if the gate created one — it always does, before the approval
    row) moves PENDING -> ACKNOWLEDGED in lockstep. Claim miss: one
    follow-up read disambiguates NOT_FOUND / EXPIRED (PENDING past TTL —
    settled via the same guarded marking the execute helper uses) /
    ALREADY_DECIDED (the row's current status rides in the detail).

    It NEVER resumes the graph — the interrupted thread stays parked in the
    checkpointer until the approval sweep recovers it
    (approval-expiry-settlement; the sweep is the ONLY resumer of settled
    rows) — and NEVER writes incident status:
    the graph's execute node is the sole incident-status writer (D9).

    The HTTP endpoint and the CLI's ``acknowledge`` subcommand share this
    core (Task 5.4e) — one source of truth for the guarded claim."""
    claimed = await claim_approval(
        db,
        thread_id,
        to_status="ACKNOWLEDGED",
        approved_by=body.acknowledged_by,
        note=body.note,
    )
    if claimed:
        op = await get_operation_by_thread(db, thread_id)
        if op is not None:
            # Lockstep: the gate created the operation PENDING before the
            # approval row; the acknowledge settles it in the same motion.
            await transition_operation(
                db, op["operation_id"], to_status="ACKNOWLEDGED",
                from_statuses=("PENDING",),
            )
        return AcknowledgeResponse(
            status="ACKNOWLEDGED",
            detail=(
                f"handled manually by {body.acknowledged_by} — no execution "
                "was approved; the graph stays parked until the approval "
                "sweep recovers it"
            ),
        )
    # Claim MISSED — disambiguate with one follow-up read; never resume.
    row = await get_approval(db, thread_id)
    if row is None:
        return AcknowledgeResponse(
            status="NOT_FOUND",
            detail=f"no approval row for thread {thread_id!r}",
        )
    if row["status"] == "PENDING":
        # A PENDING claim miss is necessarily past TTL (single decision
        # writer — the clock only moves forward between claim and read).
        await expire_pending_approval(db, thread_id)
        op = await get_operation_by_thread(db, thread_id)
        if op is not None:
            await transition_operation(
                db, op["operation_id"], to_status="EXPIRED",
                from_statuses=("PENDING",),
            )
        return AcknowledgeResponse(
            status="EXPIRED",
            detail=(
                f"approval expired at {row['expires_at']} — row marked "
                "EXPIRED; handler never invoked"
            ),
        )
    return AcknowledgeResponse(
        status="ALREADY_DECIDED",
        detail=(
            f"approval already {row['status']} — a second decision can "
            "never land (D9)"
        ),
    )


@app.post(
    "/api/v1/approvals/{thread_id}/acknowledge",
    response_model=AcknowledgeResponse,
    dependencies=[Depends(require_control_token)],
)
async def acknowledge_approval(
    request: Request, thread_id: str, body: AcknowledgeRequest
) -> AcknowledgeResponse:
    """Task 5.4d — the HTTP surface of :func:`acknowledge_core` (the CLI's
    ``acknowledge`` subcommand shares the same core). Malformed bodies ->
    422 (Pydantic); every valid request -> 200."""
    return await acknowledge_core(
        request.app.state.db, thread_id, body
    )


async def _recorded_execution(
    db: aiosqlite.Connection, op: dict
) -> ExecutionRecord | None:
    """The operation's latest attempt as an ExecutionRecord — None when
    the operation has no attempt row (a decision that never invoked the
    handler: REJECTED/EXPIRED/ACKNOWLEDGED)."""
    last = await last_attempt(db, op["operation_id"])
    if last is None:
        return None
    return ExecutionRecord.model_validate(attempt_record(op, last))


async def compose_execute_decision(
    db: aiosqlite.Connection,
    graph: CompiledStateGraph,
    req: ExecuteRequest,
) -> ExecuteResponse:
    """The six-outcome execute lifecycle (design POST /api/v1/execute) as
    a reusable helper — NO route (Task 5.5 wires the endpoint).

    Claim-first (D9): ONE conditional claim (:func:`claim_approval`)
    records the decision; the graph is resumed ONLY when the claim landed,
    and the gate then verifies the claimed ROW — it never re-decides. A
    claim miss resumes NOTHING: one follow-up read disambiguates
    NOT_FOUND / EXPIRED / ALREADY_DECIDED / IN_PROGRESS. Expiry is thus
    enforced by the claim itself, against the DB row — never against the
    checkpoint or in-memory state (D4 rule 3). The operation record
    remains the authority for outcome (D14): a re-executed SUCCEEDED
    operation answers ALREADY_DECIDED with the recorded attempt attached;
    a live EXECUTING operation answers IN_PROGRESS rather than starting a
    second handler invocation."""
    claimed = await claim_approval(
        db,
        req.thread_id,
        to_status="APPROVED" if req.approved else "REJECTED",
        approved_by=req.approved_by,
        note=req.note,
    )
    if claimed:
        # Resume ONLY on a landed claim. The resume value validates
        # against ApprovalDecision at the interrupt boundary; the gate
        # then reads the ROW and the row decides.
        await graph.ainvoke(
            Command(
                resume={
                    "approved": req.approved,
                    "approved_by": req.approved_by,
                    "note": req.note,
                }
            ),
            config={"configurable": {"thread_id": req.thread_id}},
            durability=DURABILITY,  # the module constant, never retyped
        )
        op = await get_operation_by_thread(db, req.thread_id)
        if op is None:
            # Can't happen: the gate writes the operation BEFORE the
            # approval row, so a claimed approval always has one.
            return ExecuteResponse(
                status="NOT_FOUND",
                detail=(
                    f"no operation for thread {req.thread_id!r} behind "
                    "the claimed approval"
                ),
            )
        op_id = op["operation_id"]
        status = op["status"]
        if status == "SUCCEEDED":
            return ExecuteResponse(
                status="EXECUTED",
                operation_id=op_id,
                operation_status="SUCCEEDED",
                execution=await _recorded_execution(db, op),
                detail=f"operation {op_id} SUCCEEDED",
            )
        if status == "REJECTED":
            return ExecuteResponse(
                status="REJECTED",
                operation_id=op_id,
                operation_status="REJECTED",
                detail=(
                    f"rejected by {req.approved_by} — no execution ran, "
                    "the incident is untouched"
                ),
            )
        if status in ("FAILED", "UNKNOWN"):
            # JUDGMENT (flagged in the task note): the frozen six-value
            # status enum describes what the ENDPOINT did — it executed
            # the approved action exactly once; the OUTCOME truth rides
            # ``operation_status`` (the design's dashboard mapping reads
            # operation_status for the failed/reconciling warnings,
            # design.md's approve-response mapping). The enum has no
            # FAILED/UNKNOWN value by construction, so neither invents a
            # seventh value here.
            return ExecuteResponse(
                status="EXECUTED",
                operation_id=op_id,
                operation_status=status,
                execution=await _recorded_execution(db, op),
                detail=(
                    f"operation {op_id} settled {status} — "
                    + (
                        "outcome unproven; reconciliation required (D14)"
                        if status == "UNKNOWN"
                        else "no side effect proven; retry-eligible"
                    )
                ),
            )
        if status == "EXPIRED":
            # The gate's defensive path (claim landed, but the row was
            # not APPROVED/REJECTED at resume — settled in between): the
            # gate expired the operation; no handler invocation ran.
            return ExecuteResponse(
                status="EXPIRED",
                operation_id=op_id,
                operation_status="EXPIRED",
                detail="operation expired at the gate — no execution ran",
            )
        # EXECUTING / PENDING / ACKNOWLEDGED are unreachable after a
        # completed resume (the handler is synchronous; the claim is the
        # row's only transition source). IN_PROGRESS is the least
        # dishonest answer: "not settled — the operation record is the
        # authority".
        return ExecuteResponse(
            status="IN_PROGRESS",
            operation_id=op_id,
            operation_status=status,
            detail=(
                f"operation {op_id} remained {status} after resume — "
                "inspect the operation record (can't-happen path)"
            ),
        )

    # Claim MISSED — the decision was NOT recorded here. One follow-up
    # read disambiguates; the graph is NEVER resumed on a miss.
    row = await get_approval(db, req.thread_id)
    if row is None:
        return ExecuteResponse(
            status="NOT_FOUND",
            detail=f"no approval row for thread {req.thread_id!r}",
        )
    if row["status"] == "PENDING":
        # The claim's WHERE enforces the TTL against the row: a PENDING
        # miss is necessarily an expired row (single decision writer —
        # the clock only moves forward between claim and read). Settle
        # the row AND its operation (guarded — now settled, hence
        # retention-prunable); nothing is resumed.
        await expire_pending_approval(db, req.thread_id)
        op = await get_operation_by_thread(db, req.thread_id)
        if op is not None:
            await transition_operation(
                db, op["operation_id"], to_status="EXPIRED",
                from_statuses=("PENDING",),
            )
        return ExecuteResponse(
            status="EXPIRED",
            operation_id=op["operation_id"] if op else None,
            operation_status="EXPIRED" if op else None,
            detail=(
                f"approval expired at {row['expires_at']} — the claim "
                "itself enforced the TTL; nothing was resumed"
            ),
        )
    op = await get_operation_by_thread(db, req.thread_id)
    if op is not None and op["status"] == "EXECUTING":
        return ExecuteResponse(
            status="IN_PROGRESS",
            operation_id=op["operation_id"],
            operation_status="EXECUTING",
            detail=(
                "execution already running — no second handler invocation "
                "(D14 idempotency-conflict path)"
            ),
        )
    if op is not None and op["status"] == "SUCCEEDED":
        return ExecuteResponse(
            status="ALREADY_DECIDED",
            operation_id=op["operation_id"],
            operation_status="SUCCEEDED",
            execution=await _recorded_execution(db, op),
            detail=(
                f"operation {op['operation_id']} already SUCCEEDED — "
                "recorded attempt attached (D14 idempotency)"
            ),
        )
    return ExecuteResponse(
        status="ALREADY_DECIDED",
        operation_id=op["operation_id"] if op else None,
        operation_status=op["status"] if op else None,
        detail=(
            f"approval already {row['status']} — a second decision can "
            "never land (D9)"
        ),
    )


# ---------------------------------------------------------------------------
# POST /api/v1/execute (Task 5.5 — THE BREAKING FLIP)
# ---------------------------------------------------------------------------
#
# v2's sole writer of approval decisions (design: "the endpoint is the sole
# writer of approve/reject decisions"). The v1 body {incident_id,
# dry_run_payload} is REPLACED, not preserved — openwindow's approval queue
# (the sole decision surface) posts the v2 body server-side in the same
# commit that retires the v1 approve view ("both flip together"). Malformed
# bodies -> 422 (Pydantic); every valid request -> 200 carrying the lifecycle
# outcome (never-5xx posture, same as every other endpoint).


@app.post(
    "/api/v1/execute",
    response_model=ExecuteResponse,
    dependencies=[Depends(require_control_token)],
)
async def execute_decision(request: Request, body: ExecuteRequest) -> ExecuteResponse:
    """Task 5.5 — the HTTP surface of :func:`compose_execute_decision` (the
    six-outcome lifecycle: EXECUTED | REJECTED | EXPIRED | ALREADY_DECIDED |
    NOT_FOUND | IN_PROGRESS). Claim-first: ONE conditional claim records the
    decision; the graph is resumed ONLY when the claim landed."""
    return await compose_execute_decision(
        request.app.state.db, request.app.state.graph, body
    )


# ---------------------------------------------------------------------------
# MCP mount (D6, Task 4.2) — the LAST route, always.
# ---------------------------------------------------------------------------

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
