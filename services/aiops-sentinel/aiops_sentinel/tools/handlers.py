"""The six tools (Task 4.1) — one handler per registry entry.

Contract pins honored here (design Interfaces "MCP tools" + D14):
- Every return annotation is a Pydantic model (``tools/models.py``) — never
  a bare dict (probe-verified on mcp 2.3.0: a bare dict yields
  ``structured_content=None`` even on success).
- ``ToolError`` is the only sanctioned failure: no other exception escapes a
  handler (the MCP adapter would surface it as ``UnexpectedToolError`` and
  the graph must never raise through — D7's never-5xx extends to the tool
  surface).
- Only the MUTATING side-effect POST is wrapped in ``TOOL_TIMEOUT_SECONDS``;
  read handlers are never timeout-wrapped (D14: "a hung diagnostic read must
  never masquerade as an unproven mutation").
- ``execute_remediation`` re-validates the approval row server-side, consults
  the operation record — the GATE owns its creation (D14: "created by
  policy_gate via insert-if-absent ... before any side effect"), so a missing
  row is refused, never self-healed (the tool must never fabricate a frozen
  ``dry_run_json``) — write-aheads ``EXECUTING``, and maps the side effect:
  2xx -> SUCCEEDED, definitive pre-effect error -> FAILED, timeout/5xx ->
  UNKNOWN (never a blind retry).
- v5 D1 (M1): every PRE-WRITE refusal settles the gate's write-ahead
  operation row to its natural terminal status first (REJECTED for refusals,
  EXPIRED for a TTL lapse) — the handler was never invoked, so there is no
  side-effect ambiguity and nothing to reconcile. The ledger never diverges:
  no completed analysis leaves a PENDING operation behind.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import aiosqlite
import httpx

from ..policy import _ACTION_WHITELIST
from ..store.approvals import EXECUTABLE_STATUSES, get_approval
from ..store.db import parse_utc, utc_now_text
from ..store.operations import (
    attempt_record,
    finish_attempt,
    get_operation,
    get_operation_by_thread,
    last_attempt,
    open_attempt,
    transition_operation,
)
from .models import (
    BuildDryRunIn,
    DryRunPayload,
    ExecuteRemediationIn,
    ExecuteToolResult,
    GetServiceTelemetryIn,
    GetTraceContextIn,
    IncidentFp,
    ListRecentIncidentsIn,
    QueryRunbookIn,
    RecentIncidents,
    RetrievedChunkPage,
    TelemetrySnapshot,
    TraceContext,
)
from .registry import ToolDef, ToolDeps, ToolError

log = logging.getLogger("aiops_sentinel.tools.handlers")

# The reference stack instruments exactly one service: person-api's telemetry
# endpoints and its remediation surface. Any other target is refused —
# sentinel does not invent observability or mutation paths the target does
# not expose (D14's honest floor, applied to the read/prepare tools too).
_SUPPORTED_SERVICE = "person-api"

# recent_5xx window: the contract pins no parameter (only `service`), so the
# recency window is a documented constant, not a caller knob.
_RECENT_5XX_WINDOW_SECONDS = 3600

# Raw-log excerpts are capped per incident for prompt/context economy;
# openwindow's own 8KB cap already bounds each stored log.
_RAW_LOG_EXCERPT_CHARS = 400

# D14: the mutating side-effect POST is the only timeout-wrapped call.
# approval_requests.mode ('approval'|'auto') -> execution_attempts.mode
# ('approved'|'auto') — the two DDL CHECK vocabularies differ by design.
_MODE_TO_ATTEMPT = {"auto": "auto", "approval": "approved"}

# v5 D2 (M1 amplifier): there is NO handler-local whitelist — the action set
# is policy's ``_ACTION_WHITELIST`` (imported above), the single owner next
# to ``_ACTION_RISK``. Two lists that can diverge are a guaranteed orphan
# generator: the gate would create an operation for an action the handler
# refuses.

# Approver-facing preview text + the frozen baseline the reconcile handlers
# compare against. The `*_before` key names are pinned by person-api's
# remediation docstring ("a counter strictly greater than the frozen
# *_before value proves the mutation landed"). Both actions are
# irreversible: no rollback path exists for either (entries are gone;
# connections/semaphore are recycled) — `reversible=False` is the truth the
# approver sees, not a placeholder.
_PREVIEW_EFFECTS = {
    "flush_cache": (
        "clears every cached entry in person-api's in-process cache "
        "(entries -> 0); hit/miss counters keep counting; no rollback exists"
    ),
    "reset_pool": (
        "disposes person-api's pooled DB connections and resets the "
        "concurrency semaphore to MAX_CONCURRENT; in-flight requests may see "
        "connections recycled; no rollback exists"
    ),
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _parse_ts(value: object) -> datetime | None:
    """Parse an openwindow ISO-8601 timestamp; None when absent/unparsable
    (unplaceable in a window — callers skip, never guess)."""
    if not value:
        return None
    try:
        return parse_utc(str(value))
    except (ValueError, TypeError):
        return None


async def _fetch_incidents(deps: ToolDeps) -> list[dict]:
    """openwindow's light read surface: GET /dashboard/data/ (the dashboard
    poll endpoint; uncapped — design Interfaces: "pagination added only if
    the endpoint caps results below ~500"). The v8 trim took ``raw_log`` off
    this wire — logs ride from the evidence endpoint (``_fetch_raw_log``)."""
    resp = await deps.http.get(f"{deps.settings.OPENWINDOW_URL}/dashboard/data/")
    resp.raise_for_status()
    data = resp.json()
    incidents = data.get("incidents") if isinstance(data, dict) else None
    if not isinstance(incidents, list):
        raise ToolError("openwindow /dashboard/data/ returned no incidents list")
    return incidents


async def _fetch_raw_log(
    client: httpx.AsyncClient, openwindow_url: str, incident_id: object
) -> str:
    """Best-effort raw-log fetch from the evidence endpoint (v9).

    ``GET /dashboard/incidents/{id}/raw-log/`` is the raw log's sole wire
    path since the v8 poll trim. Returns the log text, or ``""`` when there
    is no usable log: pruned/never-stored (200 + ``null`` — the endpoint
    cannot distinguish the two and neither does this), unknown incident
    (404), or an unreachable/malformed response. The last two are logged as
    warnings and NEVER raised — the v9 delta pins that an unreachable
    evidence endpoint degrades the consumer (no excerpt, incident still
    contributes), never fails it. The single fetch path both consumers
    share: ``get_trace_context`` here and the RAG incident corpus in
    ``rag/index.py`` (which imports this helper — one degradation policy).
    """
    if incident_id is None:
        return ""
    try:
        resp = await client.get(
            f"{openwindow_url}/dashboard/incidents/{incident_id}/raw-log/"
        )
        resp.raise_for_status()
        data = resp.json()
        text = data.get("raw_log") if isinstance(data, dict) else None
        return str(text) if text else ""
    except Exception as exc:  # degradation, never failure (v9 delta)
        log.warning(
            "raw-log evidence fetch failed for incident %s: %s", incident_id, exc
        )
        return ""


def _incident_fp(inc: dict) -> str:
    """Tool-derived fingerprint for an openwindow incident.

    openwindow stores NO fingerprint column (design Interfaces: "openwindow's
    Incident has no thread column (nor a fingerprint column)"), so the fp is
    derived deterministically from the stored identity fields:
    ``target_resource`` (the service — diagnose_rca ingests with
    ``target_resource = state.incident.service``) + ``root_cause`` (the
    closest stored signature proxy). The fields ride JSON-ENCODED (v9 m16):
    quoted and length-typed, so a delimiter character inside a field value
    can no longer collide two different (service, signature) pairs onto one
    fp — the old unescaped ``|`` join did exactly that. The ``openwindow``
    salt keeps the derivation provably distinct from the graph-side canonical
    fingerprint (``sha256(service|signature|endpoint)[:16]``,
    normalizer-owned) — the two must never be conflated, and this derivation
    has no endpoint to hash. Deterministic: the same stored fields always
    yield the same fp, so correlation grouping by fp is stable within the
    tool's view.
    """
    raw = json.dumps(
        ["openwindow", inc.get("target_resource") or "", inc.get("root_cause") or ""],
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _incident_fp_model(inc: dict) -> IncidentFp:
    return IncidentFp(
        fp=_incident_fp(inc),
        service=str(inc.get("target_resource") or ""),
        signature=str(inc.get("root_cause") or ""),
        status=str(inc.get("status") or ""),
        ts=str(inc.get("created_at") or ""),
    )


# ---------------------------------------------------------------------------
# Read tools (never timeout-wrapped — D14)
# ---------------------------------------------------------------------------


async def get_trace_context(inp: GetTraceContextIn, deps: ToolDeps) -> TraceContext:
    """Incident-history context for a trace (D13): openwindow records whose
    raw_log contains the trace id, or whose citations carry it (v1 citations
    are dicts with a ``trace_id`` key). Span retrieval is deferred — the
    model's ``note`` field says so explicitly.

    v9: raw logs ride from the evidence endpoint (the v8-trimmed poll
    payload no longer carries them) — fetched concurrently per incident and
    best-effort: a dead evidence endpoint degrades to "no excerpt" (citation
    matching still works), never to a failed call. EVERY incident's log is
    fetched, not just citation candidates: a trace id present ONLY in a log
    is invisible to the poll payload, so log-only matches require reading
    every non-cited log, and excerpt parity requires the cited ones too.
    Concurrency keeps the fan-out at one round-trip of wall time. The
    pre-v8 semantics are preserved exactly: citation-match OR
    trace-id-in-log -> related; every related incident with a usable log
    contributes its truncated excerpt; a pruned/missing log contributes the
    incident without one — never fabricated text.
    """
    try:
        incidents = await _fetch_incidents(deps)
        logs = await asyncio.gather(
            *(
                _fetch_raw_log(deps.http, deps.settings.OPENWINDOW_URL, inc.get("id"))
                for inc in incidents
            )
        )
        related: list[IncidentFp] = []
        excerpts: list[str] = []
        for inc, raw_log in zip(incidents, logs):
            citations = inc.get("citations")
            cited = any(
                isinstance(c, dict) and c.get("trace_id") == inp.trace_id
                for c in (citations if isinstance(citations, list) else [])
            )
            if cited or inp.trace_id in raw_log:
                related.append(_incident_fp_model(inc))
                if raw_log:
                    excerpts.append(raw_log[:_RAW_LOG_EXCERPT_CHARS])
        return TraceContext(
            trace_id=inp.trace_id,
            related_incidents=related,
            raw_log_excerpts=excerpts,
        )
    except ToolError:
        raise
    except Exception as exc:  # never raise through the graph (D7/D14)
        raise ToolError(f"get_trace_context failed: {exc}") from exc


async def get_service_telemetry(
    inp: GetServiceTelemetryIn, deps: ToolDeps
) -> TelemetrySnapshot:
    """Pool/cache counters from person-api's telemetry endpoints + recent_5xx
    from openwindow incident history.

    recent_5xx is a PROXY: the count of openwindow incidents created within
    the last ``_RECENT_5XX_WINDOW_SECONDS`` (openwindow stores no per-request
    status codes; each incident represents one 5xx chain in this stack).
    Documented, not invented — the contract pins the field, the derivation
    lives here.
    """
    try:
        if inp.service != _SUPPORTED_SERVICE:
            raise ToolError(
                f"get_service_telemetry: unsupported service {inp.service!r} — "
                f"the reference stack instruments {_SUPPORTED_SERVICE!r} only"
            )
        base = deps.settings.PERSON_API_URL
        # v9 m9: return_exceptions — BOTH legs are always awaited. A
        # one-leg failure under the default gather orphans the sibling
        # request (it keeps running un-awaited; its exception surfaces as
        # "never retrieved" noise). person-api down is a NORMAL failure
        # mode here; the first failed leg is re-raised and the outer
        # handler wraps it — the ToolError contract is unchanged.
        pool_resp, cache_resp = await asyncio.gather(
            deps.http.get(f"{base}/api/v1/telemetry/pool"),
            deps.http.get(f"{base}/api/v1/telemetry/cache"),
            return_exceptions=True,
        )
        for leg in (pool_resp, cache_resp):
            if isinstance(leg, BaseException):
                raise leg
        pool_resp.raise_for_status()
        cache_resp.raise_for_status()
        pool = pool_resp.json()
        cache = cache_resp.json()
        if not isinstance(pool, dict) or not isinstance(cache, dict):
            raise ToolError("person-api telemetry returned non-object payloads")
        incidents = await _fetch_incidents(deps)
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=_RECENT_5XX_WINDOW_SECONDS
        )
        recent_5xx = 0
        for inc in incidents:
            ts = _parse_ts(inc.get("created_at"))
            if ts is not None and ts >= cutoff:
                recent_5xx += 1
        return TelemetrySnapshot(
            service=inp.service,
            pool=pool,
            cache=cache,
            recent_5xx=recent_5xx,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"get_service_telemetry failed: {exc}") from exc


async def query_runbook(inp: QueryRunbookIn, deps: ToolDeps) -> RetrievedChunkPage:
    """D5 retrieval over the injected ``Retriever`` (stub in 4.1 tests,
    ``Fts5Retriever`` at 5.2 — same protocol, no handler change). The return
    is the WRAPPER page model: a bare ``list[RetrievedChunk]`` annotation
    would make the SDK wrap structured content as ``{"result": [...]}``
    (probe-verified), breaking uniform ``model_validate`` consumption."""
    try:
        chunks = await deps.retriever.search(inp.query, inp.k)
        return RetrievedChunkPage(chunks=list(chunks))
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"query_runbook failed: {exc}") from exc


async def list_recent_incidents(
    inp: ListRecentIncidentsIn, deps: ToolDeps
) -> RecentIncidents:
    """openwindow incidents created within ``window_seconds``, newest first.
    Incidents with absent/unparsable ``created_at`` cannot be placed in a
    window — they are skipped, never guessed."""
    try:
        incidents = await _fetch_incidents(deps)
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=inp.window_seconds)
        rows: list[tuple[datetime, IncidentFp]] = []
        for inc in incidents:
            ts = _parse_ts(inc.get("created_at"))
            if ts is None or ts < cutoff:
                continue
            rows.append((ts, _incident_fp_model(inc)))
        rows.sort(key=lambda pair: pair[0], reverse=True)
        return RecentIncidents(incidents=[model for _, model in rows])
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"list_recent_incidents failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Prepare tool (pure payload construction — never mutates, never writes)
# ---------------------------------------------------------------------------


async def build_dry_run(inp: BuildDryRunIn, deps: ToolDeps) -> DryRunPayload:
    """Non-mutating remediation preview (design tool contracts: prepare/low).

    Fetches the target's live telemetry to freeze the reconcile baseline
    (``flush_count_before`` / ``reset_count_before`` — the `*_before` keys
    person-api's remediation docstring pins). policy_gate freezes this
    payload into ``operations.dry_run_json``; execute_remediation reads the
    frozen copy server-side and never accepts a caller-supplied one.
    ``approval_id`` is None here: the preview is built at diagnose_rca,
    before any approval row exists.
    """
    try:
        if inp.target != _SUPPORTED_SERVICE:
            raise ToolError(
                f"build_dry_run: unsupported target {inp.target!r} — the "
                f"reference stack remediates {_SUPPORTED_SERVICE!r} only"
            )
        base = deps.settings.PERSON_API_URL
        if inp.action == "flush_cache":
            resp = await deps.http.get(f"{base}/api/v1/telemetry/cache")
            resp.raise_for_status()
            baseline = resp.json()["flush_count"]
            preview = {
                "expected_effect": _PREVIEW_EFFECTS["flush_cache"],
                "flush_count_before": baseline,
            }
        else:  # reset_pool
            resp = await deps.http.get(f"{base}/api/v1/telemetry/pool")
            resp.raise_for_status()
            baseline = resp.json()["reset_count"]
            preview = {
                "expected_effect": _PREVIEW_EFFECTS["reset_pool"],
                "reset_count_before": baseline,
            }
        if not isinstance(baseline, int):
            raise ToolError(
                f"build_dry_run: telemetry counter is not an integer ({baseline!r})"
            )
        return DryRunPayload(
            action=inp.action,
            target=inp.target,
            preview=preview,
            reversible=False,
            approval_id=None,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"build_dry_run failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Mutate tool (D14 operation transaction)
# ---------------------------------------------------------------------------


async def _settle_pending_operation(
    db: aiosqlite.Connection, thread_id: str, status: str
) -> None:
    """v5 D1 — settle the gate's write-ahead operation row before a
    PRE-WRITE refusal raises (the handler was never invoked: no side
    effect, no reconciliation needed, so the row's natural terminal
    status is settled, not UNKNOWN/FAILED).

    A single guarded UPDATE keyed by thread_id, ``WHERE status =
    'PENDING'``: a missing row, or one already past PENDING (concurrent
    execution, a prior settle), is a PROVABLE no-op — the guard makes
    every call site safe, including the post-EXECUTING refusals.

    Best effort: a store fault here must never mask the refusal's own
    ToolError (which is the result the gate reports), so it logs a
    warning and moves on. The ledger's crash-window sweep (boot) is the
    backstop for anything this misses."""
    try:
        await db.execute(
            "UPDATE operations SET status = ?, settled_at = ? "
            "WHERE thread_id = ? AND status = 'PENDING'",
            (status, utc_now_text(), thread_id),
        )
        await db.commit()
    except Exception:  # noqa: BLE001 — never mask the refusal ToolError
        log.warning(
            "pre-write settle of operation for thread %r -> %s failed "
            "(best-effort; boot sweep backstops)",
            thread_id,
            status,
            exc_info=True,
        )


def verdict_not_applied(reconcile_json: str | None) -> bool:
    """True when the operation's stored reconciliation verdict proves the
    mutation did NOT apply (retry-authorized per D14). Accepts both the
    /reconcile endpoint's verdict vocabulary (``"not_applied"``) and the
    handler's raw boolean (``{"applied": false}``) — the guard reads
    whatever 5.x stores, honestly. Public: the /retry endpoint's
    eligibility guard (5.4c) reads it BEFORE invoking the handler."""
    if not reconcile_json:
        return False
    try:
        data = json.loads(reconcile_json)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    if data.get("verdict") == "not_applied":
        return True
    return data.get("applied") is False


async def execute_remediation(
    inp: ExecuteRemediationIn, deps: ToolDeps
) -> ExecuteToolResult:
    """Execute a whitelisted remediation under an authorizing approval.

    Order (design execute-node contract, D14):
    1. whitelist re-check (defense in depth — the Pydantic Literal guards
       the MCP boundary, but the design pins the whitelist INSIDE this
       handler; a ``model_copy`` bypass or a future unvalidated caller must
       not reach the store). ToolError — and per v5 D1 the write-ahead
       operation row settles REJECTED first (no-op when absent). The set IS
       ``policy._ACTION_WHITELIST`` (v5 D2: one list, policy owns it).
    2. server-side approval re-validation (D4 rule 4): the row decides, not
       the client's claim — existence, executable status, action/target
       match.
    3. operation consult: SUCCEEDED -> ALREADY_SUCCEEDED short-circuit with
       the recorded result; live EXECUTING -> ToolError conflict;
       REJECTED/EXPIRED/ACKNOWLEDGED -> terminal, never resurrected;
       UNKNOWN -> only with a stored ``not_applied`` verdict (never a blind
       retry); PENDING/FAILED -> proceed.
    4. TTL gates FIRST execution only (D4 rule 4: "an expired approval can
       never execute"); the operation record authorizes retries, not the
       approval window (D14's /retry contract: "the approval TTL does not
       gate retries").
    5. write-ahead EXECUTING (guarded transition — a lost race is a
       conflict), then the attempt row (``attempt_no = max+1``).
    6. side-effect POST under ``TOOL_TIMEOUT_SECONDS`` — the only
       timeout-wrapped call in the tool surface: timeout/5xx -> UNKNOWN
       (outcome unproven, reconcile required), definitive pre-effect
       errors (4xx, connect failures) -> FAILED, 2xx -> SUCCEEDED.
    """
    if inp.action not in _ACTION_WHITELIST:
        # v5 D1: refuse BEFORE any write, but settle the write-ahead row
        # first — no-op when absent (a direct MCP call outside the graph
        # never had a row). The refusal is terminal; nothing to reconcile.
        await _settle_pending_operation(deps.db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"action {inp.action!r} is not whitelisted "
            f"({', '.join(sorted(_ACTION_WHITELIST))})"
        )
    try:
        return await _execute_validated(inp, deps)
    except ToolError:
        raise
    except Exception as exc:
        # Includes store faults mid-transaction: the operation stays
        # EXECUTING, the startup sweep (5.1) resolves it to UNKNOWN, and
        # reconciliation proves the outcome — the crash-window class D14
        # designed for. Never invented, never blind-retried.
        raise ToolError(f"execute_remediation failed: {exc}") from exc


async def _execute_validated(
    inp: ExecuteRemediationIn, deps: ToolDeps
) -> ExecuteToolResult:
    db = deps.db

    # (2) approval re-validation — the client's approval_id is a claim.
    # v5 D1: every refusal below settles the write-ahead row first
    # (REJECTED — the handler was never invoked; the guarded UPDATE makes
    # absent/non-PENDING rows provable no-ops).
    approval = await get_approval(db, inp.approval_id)
    if approval is None:
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"approval {inp.approval_id!r} not found — server-side "
            "re-validation failed (D4 rule 4)"
        )
    if approval["status"] not in EXECUTABLE_STATUSES:
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"approval {inp.approval_id!r} is not executable: "
            f"status {approval['status']}"
        )
    if approval["action"] != inp.action or approval["target"] != inp.target:
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"approval {inp.approval_id!r} covers "
            f"{approval['action']}@{approval['target']}, invocation asks "
            f"{inp.action}@{inp.target} — action/target mismatch"
        )

    # (3) operation consult — the gate owns creation (D14); a missing row
    # is refused, never self-healed (no fabricated dry_run_json).
    operation = await get_operation_by_thread(db, inp.approval_id)
    if operation is None:
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"no operation row for thread {inp.approval_id!r} — policy_gate "
            "owns operation creation (D14); refusing to execute an ungated "
            "action"
        )
    op_status = operation["status"]
    op_id = operation["operation_id"]
    if op_status == "SUCCEEDED":
        last = await last_attempt(db, op_id)
        attempt = attempt_record(operation, last) if last else {}
        return ExecuteToolResult(
            status="ALREADY_SUCCEEDED",
            operation_id=op_id,
            operation_status="SUCCEEDED",
            detail=(
                f"operation already SUCCEEDED (attempt "
                f"{last['attempt_no'] if last else '?'}) — idempotent "
                "short-circuit (D14)"
            ),
            duration_ms=(
                int(last["duration_ms"])
                if last and last["duration_ms"] is not None
                else 0
            ),
            attempt=attempt,
        )
    if op_status == "EXECUTING":
        # v5 D1: a live EXECUTING row is not PENDING — the settle is a
        # provable no-op; called anyway so every pre-write refusal runs the
        # same path (the guard is the safety).
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"operation {op_id} is EXECUTING — live conflict; no second "
            "invocation (D14 idempotency-conflict path)"
        )
    if op_status in ("REJECTED", "EXPIRED", "ACKNOWLEDGED"):
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"operation {op_id} is terminal ({op_status}) — never "
            "resurrected (D14); a re-approved incident is a new analysis, "
            "hence a new thread and a new operation"
        )
    if op_status == "UNKNOWN" and not verdict_not_applied(
        operation["reconcile_json"]
    ):
        await _settle_pending_operation(db, inp.approval_id, "REJECTED")
        raise ToolError(
            f"operation {op_id} is UNKNOWN without a stored not_applied "
            "verdict — operator reconcile required; never blind-retry (D14)"
        )
    first_execution = op_status == "PENDING"

    # (4) TTL gates first execution only (see docstring; D14 /retry).
    if first_execution and approval.get("expires_at"):
        if parse_utc(approval["expires_at"]) <= datetime.now(timezone.utc):
            # v5 D1: a TTL lapse settles the row EXPIRED — the approval
            # lifecycle vocabulary the row already carries.
            await _settle_pending_operation(db, inp.approval_id, "EXPIRED")
            raise ToolError(
                f"approval {inp.approval_id!r} expired at "
                f"{approval['expires_at']} — expired approvals can never "
                "execute (D4 rule 4)"
            )

    # (5) write-ahead EXECUTING — guarded single statement; a lost race is
    # the conflict path, not a crash.
    moved = await transition_operation(
        db, op_id, to_status="EXECUTING",
        from_statuses=("PENDING", "FAILED", "UNKNOWN"),
    )
    if not moved:
        fresh = await get_operation(db, op_id)
        raise ToolError(
            f"operation {op_id} left "
            f"{fresh['status'] if fresh else '?'} between consult and "
            "write-ahead — guarded transition lost the race (D14)"
        )
    attempt = await open_attempt(
        db,
        operation_id=op_id,
        thread_id=inp.approval_id,
        mode=_MODE_TO_ATTEMPT[approval["mode"]],
    )

    # (6) side effect — the frozen operation fields drive the POST, not the
    # caller's args (verified equal by the approval match check). The ONLY
    # timeout-wrapped call in the surface (D14). v4 D1: present the shared
    # control-plane token when configured; unconfigured, no header rides and
    # person-api fail-closes its own side (503) — the chain stays closed.
    url = (
        f"{deps.settings.PERSON_API_URL}/api/v1/remediation/{operation['action']}"
    )
    headers: dict[str, str] = {}
    if deps.settings.CONTROL_TOKEN:
        headers["Authorization"] = f"Bearer {deps.settings.CONTROL_TOKEN}"
    started = time.monotonic()
    outcome: str
    result: dict | None = None
    error: str | None = None
    try:
        resp = await asyncio.wait_for(
            deps.http.post(url, headers=headers), timeout=deps.settings.TOOL_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        outcome = "UNKNOWN"
        error = (
            f"side effect did not confirm within "
            f"TOOL_TIMEOUT_SECONDS={deps.settings.TOOL_TIMEOUT_SECONDS}s — "
            "outcome unproven; reconcile required (D14)"
        )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        outcome = "FAILED"
        error = "never reached person-api — no side effect occurred"
    except httpx.TimeoutException as exc:
        # v11 M-1 — Read/Write/Pool timeout: the request MAY have landed
        # (a read stall means the POST went out). UNKNOWN, reconcile —
        # never the pre-write "never reached" verdict. ConnectTimeout is
        # already caught above (it means the connection never formed).
        # The message names NO settings value: this branch also guards
        # injected clients whose timeout is not ours to name.
        outcome = "UNKNOWN"
        error = (
            f"client-side timeout mid-call ({exc!r}) — outcome unproven; "
            "reconcile required (D14)"
        )
    except httpx.TransportError as exc:
        outcome = "UNKNOWN"
        error = f"transport fault mid-call ({exc!r}) — outcome unproven"
    else:
        if 200 <= resp.status_code < 300:
            outcome = "SUCCEEDED"
            try:
                result = resp.json()
                if not isinstance(result, dict):
                    result = {}
            except ValueError:
                result = {}
                error = (
                    "2xx but response body was not JSON — mutation applied, "
                    "result unrecorded"
                )
        elif resp.status_code >= 500:
            outcome = "UNKNOWN"
            error = (
                f"person-api answered {resp.status_code} mid-flight — the "
                "mutation may have landed; reconciliation proves it (the "
                "endpoint's never-5xx posture makes this an infrastructure "
                "fault)"
            )
        else:
            outcome = "FAILED"
            error = (
                f"person-api rejected the action: {resp.status_code} "
                f"{resp.text[:200]}"
            )
    duration_ms = int((time.monotonic() - started) * 1000)

    await finish_attempt(
        db,
        attempt["attempt_id"],
        status=outcome,
        result=result,
        error=error,
        duration_ms=duration_ms,
    )
    moved = await transition_operation(
        db, op_id, to_status=outcome, from_statuses=("EXECUTING",)
    )
    if not moved:
        # Impossible unless a second writer touched the row — surface it
        # honestly; the re-read operation row below is authoritative.
        error = (error or "") + " | guarded transition EXECUTING->" + outcome + " did not land"

    operation = await get_operation(db, op_id)
    finished = await last_attempt(db, op_id)
    tool_status = {"SUCCEEDED": "EXECUTED", "FAILED": "FAILED", "UNKNOWN": "UNKNOWN"}[
        outcome
    ]
    detail = error or (
        f"person-api applied {operation['action']}@{operation['target']}"
        + (
            f" at {result.get('applied_at')}"
            if result and result.get("applied_at")
            else ""
        )
    )
    return ExecuteToolResult(
        status=tool_status,
        operation_id=op_id,
        operation_status=operation["status"] if operation else outcome,
        detail=detail,
        duration_ms=duration_ms,
        attempt=attempt_record(operation, finished) if operation and finished else {},
    )


# ---------------------------------------------------------------------------
# Reconcile handlers (D14/F1 — one per whitelisted mutating action)
# ---------------------------------------------------------------------------


async def _reconcile_via_counter(
    operation: dict,
    deps: ToolDeps,
    *,
    telemetry_path: str,
    counter_key: str,
    baseline_key: str,
) -> dict:
    """Shared counter-proof reconcile: compare the LIVE monotonic counter
    against the FROZEN dry-run baseline. ``applied=True`` only when the
    counter strictly advanced; ``== baseline`` proves non-application; a
    counter that went BACKWARDS means the target restarted (person-api's
    counters reset to 0) — uninterpretable, ``None``. Unreachable target or
    missing baseline -> ``None``. Never invented proof (F1): the verdict is
    derived from the target's own state, always.

    Returns the ``{applied, evidence}`` shape; the /reconcile endpoint (5.x)
    owns recording the verdict through guarded transitions.
    """
    try:
        frozen = json.loads(operation["dry_run_json"])
        baseline = frozen.get("preview", {}).get(baseline_key)
    except (ValueError, TypeError, AttributeError):
        return {
            "applied": None,
            "evidence": {
                "reason": f"frozen dry run carries no {baseline_key} — "
                "baseline uninterpretable"
            },
        }
    if not isinstance(baseline, int):
        return {
            "applied": None,
            "evidence": {
                "reason": f"frozen baseline {baseline_key} is not an integer"
            },
        }
    # v9 m8: the fault classes are SEPARATED and logged — only transport/
    # status faults mean "unreachable"; a 200 with a malformed or wrong-
    # shaped body is a payload fault, not a dead endpoint. The blanket
    # except used to mislabel JSON/KeyError/TypeError faults as "unreachable"
    # with no log line, sending operators to the wrong host.
    try:
        resp = await deps.http.get(
            f"{deps.settings.PERSON_API_URL}{telemetry_path}"
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning(
            "reconcile telemetry fetch failed (%s): %s", telemetry_path, exc
        )
        return {
            "applied": None,
            "evidence": {
                "reason": "telemetry endpoint unreachable — verdict "
                "undecidable"
            },
        }
    try:
        live = int(resp.json()[counter_key])
    except (KeyError, TypeError, ValueError) as exc:
        log.warning(
            "reconcile telemetry payload unusable (%s): %s: %s",
            telemetry_path,
            type(exc).__name__,
            exc,
        )
        return {
            "applied": None,
            "evidence": {
                "reason": "telemetry payload unusable "
                f"({type(exc).__name__}) — verdict undecidable"
            },
        }
    evidence = {baseline_key: baseline, "live": {counter_key: live}}
    if live > baseline:
        return {"applied": True, "evidence": evidence}
    if live == baseline:
        return {"applied": False, "evidence": evidence}
    return {
        "applied": None,
        "evidence": {
            **evidence,
            "reason": "counter went backwards — target restarted since the "
            "dry run; uninterpretable",
        },
    }


async def reconcile_flush_cache(operation: dict, deps: ToolDeps) -> dict:
    """flush_cache reconciles against person-api's CACHE telemetry (D14)."""
    return await _reconcile_via_counter(
        operation,
        deps,
        telemetry_path="/api/v1/telemetry/cache",
        counter_key="flush_count",
        baseline_key="flush_count_before",
    )


async def reconcile_reset_pool(operation: dict, deps: ToolDeps) -> dict:
    """reset_pool reconciles against person-api's POOL telemetry (D14)."""
    return await _reconcile_via_counter(
        operation,
        deps,
        telemetry_path="/api/v1/telemetry/pool",
        counter_key="reset_count",
        baseline_key="reset_count_before",
    )


# ---------------------------------------------------------------------------
# Registry entries (build_registry() assembles these — no second tool list)
# ---------------------------------------------------------------------------


def get_trace_context_def() -> ToolDef:
    return ToolDef(
        name="get_trace_context",
        description=(
            "Incident-history context for a trace_id: related openwindow "
            "incidents + raw-log excerpts. Span retrieval is deferred (D13) "
            "— the note field says so explicitly."
        ),
        kind="read",
        risk_class="none",
        in_model=GetTraceContextIn,
        out_model=TraceContext,
        handler=get_trace_context,
    )


def get_service_telemetry_def() -> ToolDef:
    return ToolDef(
        name="get_service_telemetry",
        description=(
            "Pool/cache counters from person-api's telemetry endpoints + "
            "recent_5xx from openwindow incident history (proxy: incidents "
            "created within the last hour)."
        ),
        kind="read",
        risk_class="none",
        in_model=GetServiceTelemetryIn,
        out_model=TelemetrySnapshot,
        handler=get_service_telemetry,
    )


def query_runbook_def() -> ToolDef:
    return ToolDef(
        name="query_runbook",
        description=(
            "FTS5 retrieval over the runbook corpus (D5). Returns a page of "
            "RetrievedChunk hits (wrapper model — the SDK would otherwise "
            "wrap a bare list's structured content)."
        ),
        kind="read",
        risk_class="none",
        in_model=QueryRunbookIn,
        out_model=RetrievedChunkPage,
        handler=query_runbook,
    )


def list_recent_incidents_def() -> ToolDef:
    return ToolDef(
        name="list_recent_incidents",
        description=(
            "openwindow incidents created within a window, newest first. "
            "fp is tool-derived (openwindow stores no fingerprint column) — "
            "salted, deterministic, never conflated with the graph-side "
            "canonical fingerprint."
        ),
        kind="read",
        risk_class="none",
        in_model=ListRecentIncidentsIn,
        out_model=RecentIncidents,
        handler=list_recent_incidents,
    )


def build_dry_run_def() -> ToolDef:
    return ToolDef(
        name="build_dry_run",
        description=(
            "Non-mutating remediation preview: fetches the target's live "
            "telemetry to freeze the reconcile baseline (*_before counters). "
            "policy_gate freezes this payload into operations.dry_run_json."
        ),
        kind="prepare",
        risk_class="low",
        in_model=BuildDryRunIn,
        out_model=DryRunPayload,
        handler=build_dry_run,
    )


def execute_remediation_def() -> ToolDef:
    return ToolDef(
        name="execute_remediation",
        description=(
            "Execute a whitelisted remediation under an authorizing "
            "approval: server-side approval re-validation (D4 rule 4), D14 "
            "operation transaction (write-ahead EXECUTING, attempt rows, "
            "timeout -> UNKNOWN), idempotent short-circuit on SUCCEEDED."
        ),
        kind="mutate",
        risk_class="high",
        in_model=ExecuteRemediationIn,
        out_model=ExecuteToolResult,
        handler=execute_remediation,
        reconcile={
            "flush_cache": reconcile_flush_cache,
            "reset_pool": reconcile_reset_pool,
        },
    )