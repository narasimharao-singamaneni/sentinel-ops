"""D10 ROI v2/v3 — real counters, approval-wait time, checked write-back.

v1 could not measure what v2 measures: the distinct counters came from the
correlation window's REAL values (v1 hardcoded both to 1, so the adjustment
terms could never fire — M9), the approval wait is attributable because
approvals are durable, and the write-back checks the response status
(v1 fired and ignored — silent divergence, M9).

v3 (sentinel-ops-v3) changed the MATH, not the shape:

- ``agent_seconds`` — v3 D1: measured from ``received_at`` (the server
  clock stamped at analyze entry by every entry point), NOT from the
  event's ``timestamp`` — a backfilled or manually-posted event carrying a
  stale or future stamp reports honest processing time, not the stamp
  delta. ``approval_wait_seconds`` is still subtracted (human time is
  attributed separately — subtracting it keeps agent time honest on the
  APPROVAL path), floored at 0.
- ``tool_seconds`` — the side-effect handler's measured duration
  (``execution.duration_ms``), the only tool time the state carries.
- ``manual_base_minutes`` — the TOP-citation runbook chunk's frontmatter
  ``manual_triage_base_minutes`` from ``rag_chunks.meta_json`` (D10 caps
  at the top citation to avoid double-count across cited docs); absent or
  undeclared -> ``FALLBACK_BASE_MINUTES`` (v1's constant, kept).
- ``time_saved_minutes`` — v1's shape (``manual_estimate - agent time``)
  with v3's honest measurement. ``tool_seconds`` is NOT subtracted as well
  — it is a subset of ``agent_seconds``; subtracting both would
  double-count.
- The estimate formula keeps v1's shape with v3 D2's credit term:
  ``clamp(base + 15*max(0, sigs-1) + 20*max(0, svcs-1) + 60*confidence,
  5, 480)`` — the confidence credit scales WITH confidence (conf 0.0 earns
  zero), replacing v1's ``60*(1-confidence)`` which paid a failed RCA for
  its failure.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import aiosqlite
import httpx

from .graph.state import GraphState, RoiReport
from .store.approvals import get_approval

log = logging.getLogger("aiops_sentinel.roi")

# v1 constants, kept verbatim (app/roi.py at git HEAD).
FALLBACK_BASE_MINUTES = 180.0
MIN_ESTIMATE_MINUTES = 5.0
MAX_ESTIMATE_MINUTES = 480.0


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _parse_ts(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


async def _manual_base_minutes(db: aiosqlite.Connection, state: GraphState) -> float:
    """The top-citation runbook's declared manual-triage base (D10: top
    citation only — summing per cited doc double-counts). The first chunk
    citation whose chunk exists and declares ``manual_triage_base_minutes``
    wins; nothing declared -> the fallback base (recorded in the report —
    the estimate stays honest about its source)."""
    rca = state.rca
    if rca is not None:
        for citation in rca.evidence_citations:
            if citation.kind != "chunk":
                continue
            async with db.execute(
                "SELECT meta_json FROM rag_chunks WHERE chunk_id = ?",
                (citation.ref,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                continue
            try:
                meta = json.loads(row[0]) if row[0] else {}
            except (TypeError, ValueError):
                meta = {}
            value = meta.get("manual_triage_base_minutes")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
    return FALLBACK_BASE_MINUTES


async def _approval_wait_seconds(db: aiosqlite.Connection, state: GraphState) -> float:
    """``decided_at - created_at`` from the approval row — new in v2, only
    possible because approvals are durable. The APPROVAL_REQUIRED path
    only; AUTO executions report 0 (correct, not missing — D10's
    trade-off), and a thread with no row (MANUAL_REVIEW) reports 0."""
    if state.policy is None or state.policy.mode != "APPROVAL_REQUIRED":
        return 0.0
    row = await get_approval(db, state.thread_id)
    if row is None:
        return 0.0
    created = _parse_ts(row.get("created_at"))
    decided = _parse_ts(row.get("decided_at"))
    if created is None or decided is None:
        return 0.0
    return max(0.0, (decided - created).total_seconds())


def _estimate(
    base: float,
    distinct_signatures: int,
    distinct_services: int,
    confidence: float,
) -> tuple[float, dict[str, float]]:
    """v1's formula shape (app/roi.py at git HEAD) with v3 D2's credit term:
    the confidence adjustment is ``60 x confidence`` minutes of credit —
    confidence-scaled, so conf 0.0 earns zero — replacing v1's
    ``60 x (1 - confidence)``, which paid a failed RCA for its failure.
    Returns (clamped estimate, the unclamped adjustment terms)."""
    signature_adjustment = 15.0 * max(0, distinct_signatures - 1)
    service_adjustment = 20.0 * max(0, distinct_services - 1)
    confidence_adjustment = 60.0 * max(0.0, confidence)
    estimate = _clamp(
        base + signature_adjustment + service_adjustment + confidence_adjustment,
        MIN_ESTIMATE_MINUTES,
        MAX_ESTIMATE_MINUTES,
    )
    return estimate, {
        "signature_adjustment": signature_adjustment,
        "service_adjustment": service_adjustment,
        "confidence_adjustment": confidence_adjustment,
    }


def _derive_outcome(state: GraphState) -> str:
    """The D4 derivation — pure over the state the graph already carries
    (no gate return-value change):

    - execution present                        -> ``executed``
    - claimed ``approved == False``            -> ``rejected``
    - MANUAL_REVIEW policy                    -> ``manual_review``
    - APPROVAL_REQUIRED without a claimed      -> ``expired``
      decision (incl. sweep-settled)
    - else                                    -> ``not_executed``

    The sweep-settled case needs no identity check: the gate's defensive
    path (nodes.py) stamps ``approval: None`` for any non-APPROVED/REJECTED
    row — the sweep's synthetic decision is validated at the interrupt
    boundary but NEVER lands in state — so a sweep resume arrives here as
    APPROVAL_REQUIRED + no claimed decision. A claimed rejection is always
    a human's: it lands only when the gate read a REJECTED row back."""
    if state.execution is not None:
        return "executed"
    if state.approval is not None and not state.approval.approved:
        return "rejected"
    if state.policy is not None and state.policy.mode == "MANUAL_REVIEW":
        return "manual_review"
    if state.policy is not None and state.policy.mode == "APPROVAL_REQUIRED":
        return "expired"
    return "not_executed"


async def compute_roi(db: aiosqlite.Connection, state: GraphState) -> RoiReport:
    """Build the report; the caller (finalize) owns the write-back status.
    Graph topology guarantees ``rca`` and ``correlation`` are present by
    the time finalize runs (diagnose_rca / correlate_and_retrieve always
    precede it)."""
    base = await _manual_base_minutes(db, state)
    approval_wait = await _approval_wait_seconds(db, state)

    correlation = state.correlation
    signatures = correlation.distinct_error_signatures if correlation else 1
    services = correlation.distinct_services if correlation else 1
    confidence = state.rca.confidence if state.rca is not None else 1.0

    estimate, adjustments = _estimate(base, signatures, services, confidence)

    # v3 D1 — the measurement basis is received_at (the server clock
    # stamped at analyze entry), NEVER the event's own timestamp: a
    # backfilled event with a stale stamp reports honest processing time,
    # not hours of "agent time"; a future stamp cannot book negative time.
    # approval_wait stays subtracted — human time is attributed separately
    # (the APPROVAL path's park time is not agent work), floored at 0.
    received = state.received_at
    if received.tzinfo is None:
        received = received.replace(tzinfo=timezone.utc)
    wall = (datetime.now(timezone.utc) - received).total_seconds()
    agent_seconds = max(0.0, wall - approval_wait)

    execution = state.execution
    tool_seconds = (
        execution.duration_ms / 1000.0
        if execution is not None and execution.duration_ms is not None
        else 0.0
    )

    return RoiReport(
        manual_base_minutes=base,
        agent_seconds=round(agent_seconds, 2),
        tool_seconds=round(tool_seconds, 2),
        approval_wait_seconds=round(approval_wait, 2),
        distinct_error_signatures=signatures,
        distinct_services=services,
        # v1's shape: manual estimate minus the agent's own time. The agent
        # did in seconds what the estimate says takes minutes.
        time_saved_minutes=round(estimate - agent_seconds / 60.0, 2),
        adjustment_factors=adjustments,
        writeback_status="not_attempted",
        # D4/D5: the formula above runs for EVERY outcome; the outcome
        # only stamps what the lifecycle was, so the card can suppress the
        # savings headline for non-executed rows without zeroing anything.
        outcome=_derive_outcome(state),
    )


async def write_back_roi(
    http: httpx.AsyncClient,
    *,
    openwindow_url: str,
    incident_id: str,
    roi: RoiReport,
) -> bool:
    """D10 checked write-back: ``POST /api/v1/incidents/{id}/roi`` with the
    response status CHECKED (v1 fired and ignored — M9). One retry on
    5xx/transport failure, then a structured log line; the caller sets
    ``roi.writeback_status``. 4xx is not retryable. ROI is never a reason
    to 5xx — this returns False, it never raises."""
    endpoint = f"{openwindow_url}/api/v1/incidents/{incident_id}/roi"
    payload = {"roi": roi.model_dump(mode="json")}
    for attempt in (1, 2):
        try:
            resp = await http.post(endpoint, json=payload)
        except httpx.TransportError as exc:
            log.warning(
                "roi write-back attempt %d/2: transport failure (%r)",
                attempt,
                exc,
            )
            continue
        if 200 <= resp.status_code < 300:
            return True
        log.warning(
            "roi write-back attempt %d/2: openwindow answered %d",
            attempt,
            resp.status_code,
        )
        if resp.status_code < 500:
            break  # 4xx — the id or the body is wrong; retrying cannot help
    return False
