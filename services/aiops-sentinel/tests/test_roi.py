"""sentinel-ops-v3 D1/D2 — ROI honesty, direct unit tests.

v3 changed the MATH, not the shape (roi.py's module docstring): the
measurement basis is ``received_at`` (the server clock stamped at analyze
entry), never the event's own ``timestamp`` — a backfilled event carrying a
stale or future stamp reports honest processing time, not the stamp delta —
and the confidence credit scales WITH confidence (``60 x conf``), replacing
v1's ``60 x (1 - conf)`` which paid a failed RCA for its failure.

v2's honesty mechanism survives: ``approval_wait_seconds`` (the approval
row's decided-at minus created-at) is still subtracted from agent time —
human park time is attributed separately.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aiops_sentinel.graph.state import (
    ApprovalDecision,
    Correlation,
    ExecutionRecord,
    GraphState,
    PolicyDecision,
    RCAResult,
)
from aiops_sentinel.roi import FALLBACK_BASE_MINUTES, compute_roi
from aiops_sentinel.store.approvals import insert_approval_if_absent

from test_graph import make_incident

THREAD = "incident-" + "f" * 16 + "-" + "a1b2c3d4"


def _ts(moment: datetime) -> str:
    """The store's TEXT timestamp format (one format, one parser)."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _state(
    *,
    received_at: datetime | None = None,
    confidence: float = 0.9,
    event_timestamp: datetime | None = None,
    policy: PolicyDecision | None = None,
    thread_id: str = THREAD,
    approval: ApprovalDecision | None = None,
    execution: ExecutionRecord | None = None,
) -> GraphState:
    """A finalize-shaped state: rca + correlation always present (the graph
    topology guarantees them by the time finalize runs). No citations ->
    the fallback manual base (180)."""
    return GraphState(
        thread_id=thread_id,
        incident=make_incident(
            timestamp=(event_timestamp or datetime.now(timezone.utc)).isoformat()
        ),
        correlation=Correlation(
            window_events=1, distinct_error_signatures=1, distinct_services=1
        ),
        rca=RCAResult(
            root_cause="cache exhaustion",
            confidence=confidence,
            evidence_citations=[],
            dry_run_action="flush_cache",
            reasoning="cache counters show exhaustion",
        ),
        policy=policy,
        approval=approval,
        execution=execution,
        received_at=received_at or datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# D1 — the basis is received_at, never the event timestamp
# ---------------------------------------------------------------------------


async def test_roi_agent_seconds_basis_is_received_at_fresh_stamp(db) -> None:
    """Fresh stamp: agent_seconds is the processing time, NOT the event's
    stamp delta — the event here is a week old, and the v2 basis (the event
    timestamp) would have booked ~604,800s of 'agent time'."""
    state = _state(event_timestamp=datetime.now(timezone.utc) - timedelta(days=7))
    roi = await compute_roi(db, state)
    assert roi.agent_seconds < 60.0  # honest processing time, seconds
    assert roi.time_saved_minutes > 0  # estimate minus seconds of agent time


async def test_roi_backfilled_stale_stamp_reports_honest_processing_time(db) -> None:
    """The backfill scenario (tasks 4.2): the event was stamped 5 hours ago
    and is posted NOW. v2's basis booked 5h of agent time -> a NEGATIVE
    time saved. v3: agent_seconds is the honest (tiny) processing time and
    time_saved stays positive at the estimate."""
    state = _state(event_timestamp=datetime.now(timezone.utc) - timedelta(hours=5))
    roi = await compute_roi(db, state)
    assert roi.agent_seconds < 60.0
    assert roi.time_saved_minutes > 0
    # The estimate: fallback base (no citations) + the conf-0.9 credit.
    assert roi.manual_base_minutes == FALLBACK_BASE_MINUTES
    expected = FALLBACK_BASE_MINUTES + 54.0 - roi.agent_seconds / 60.0
    assert roi.time_saved_minutes == pytest.approx(expected, abs=0.05)


async def test_roi_future_received_at_floors_agent_seconds(db) -> None:
    """A future stamp (clock skew on the reporter's side cannot reach the
    basis, but a skewed SERVER clock can): agent_seconds floors at 0 and
    time_saved stays at the estimate — never negative."""
    state = _state(received_at=datetime.now(timezone.utc) + timedelta(hours=1))
    roi = await compute_roi(db, state)
    assert roi.agent_seconds == 0.0
    assert roi.time_saved_minutes == pytest.approx(FALLBACK_BASE_MINUTES + 54.0)


# ---------------------------------------------------------------------------
# D2 — the confidence credit scales WITH confidence
# ---------------------------------------------------------------------------


async def test_roi_confidence_credit_scales_with_confidence(db) -> None:
    """conf 0.9 earns 54 minutes of credit; conf 0.0 earns ZERO (v1's
    60 x (1 - conf) paid 60 minutes for a failed RCA). The estimate moves
    with the credit: 180 + 54 vs 180 + 0."""
    high = await compute_roi(db, _state(confidence=0.9))
    assert high.adjustment_factors["confidence_adjustment"] == pytest.approx(54.0)
    assert high.time_saved_minutes == pytest.approx(
        FALLBACK_BASE_MINUTES + 54.0 - high.agent_seconds / 60.0, abs=0.05
    )

    zero = await compute_roi(db, _state(confidence=0.0))
    assert zero.adjustment_factors["confidence_adjustment"] == pytest.approx(0.0)
    assert zero.time_saved_minutes == pytest.approx(
        FALLBACK_BASE_MINUTES - zero.agent_seconds / 60.0, abs=0.05
    )


# ---------------------------------------------------------------------------
# v2's honesty mechanism survives: approval wait is still subtracted
# ---------------------------------------------------------------------------


async def test_roi_approval_wait_still_subtracted(db) -> None:
    """The APPROVAL path: the row's park time (created 40s ago, decided
    just now) is subtracted from agent time — a state received 45s ago
    reports ~5s of agent time, not 45s. Human time is attributed
    separately (approval_wait_seconds), never double-counted."""
    now = datetime.now(timezone.utc)
    await insert_approval_if_absent(
        db,
        thread_id=THREAD,
        incident_fp="f" * 16,
        service="person-api",
        action="reset_pool",
        target="person-api",
        risk_class="high",
        confidence=0.9,
        mode="approval",
        status="APPROVED",
        created_at=_ts(now - timedelta(seconds=40)),
        decided_at=_ts(now),
    )
    state = _state(
        received_at=now - timedelta(seconds=45),
        policy=PolicyDecision(
            mode="APPROVAL_REQUIRED",
            risk_class="high",
            reasons=["reset_pool is high risk — approval required (D8)"],
        ),
    )
    roi = await compute_roi(db, state)
    assert roi.approval_wait_seconds == pytest.approx(40.0, abs=2.0)
    assert roi.agent_seconds == pytest.approx(5.0, abs=3.0)  # 45s wall - 40s wait


# ---------------------------------------------------------------------------
# approval-expiry-settlement D4 — the outcome derivation matrix
# ---------------------------------------------------------------------------


async def test_roi_outcome_derivation_matrix(db) -> None:
    """All five outcomes derive from state the graph already carries, and
    NOTHING ELSE MOVES: the payloads are byte-identical apart from
    ``outcome``. The pins that make byte-identity possible: a future
    ``received_at`` floors agent_seconds at 0 (D1's own floor), the row's
    ``created_at == decided_at`` keeps approval_wait at 0 wherever the row
    is read, and the execution record carries no duration (tool_seconds 0
    in every case). The estimate inputs are constant by construction —
    fallback base, one signature, one service, conf 0.9."""
    now = datetime.now(timezone.utc)
    later = now + timedelta(hours=1)  # agent_seconds == 0.0 in every case
    approval_policy = PolicyDecision(
        mode="APPROVAL_REQUIRED",
        risk_class="high",
        reasons=["reset_pool is high risk — approval required (D8)"],
    )
    # One row serves the APPROVAL_REQUIRED cases: decided == created -> the
    # wait term is 0.0 whether the state claims a decision or not.
    await insert_approval_if_absent(
        db,
        thread_id=THREAD,
        incident_fp="f" * 16,
        service="person-api",
        action="reset_pool",
        target="person-api",
        risk_class="high",
        confidence=0.9,
        mode="approval",
        status="REJECTED",
        created_at=_ts(now),
        decided_at=_ts(now),
    )
    execution = ExecutionRecord(
        execution_id="att-matrix",
        operation_id="op-matrix",
        attempt_no=1,
        thread_id=THREAD,
        incident_fp="f" * 16,
        action="reset_pool",
        target="person-api",
        mode="approved",
        status="SUCCEEDED",
        model="stub",
        started_at=now,
    )  # duration_ms None -> tool_seconds 0.0 in every case
    cases = {
        "executed": _state(
            received_at=later, policy=approval_policy, execution=execution
        ),
        "rejected": _state(
            received_at=later,
            policy=approval_policy,
            approval=ApprovalDecision(approved=False, approved_by="operator@test"),
        ),
        "manual_review": _state(
            received_at=later, policy=PolicyDecision(mode="MANUAL_REVIEW")
        ),
        # The sweep-settled shape: the defensive path stamped approval None
        # (nodes.py) — APPROVAL_REQUIRED with no claimed decision IS expired.
        "expired": _state(received_at=later, policy=approval_policy),
        "not_executed": _state(received_at=later),  # the else-branch catch-all
    }
    payloads: dict[str, dict] = {}
    for expected, state in cases.items():
        roi = await compute_roi(db, state)
        assert roi.outcome == expected, f"derivation gave {roi.outcome!r}"
        payloads[expected] = {
            k: v for k, v in roi.model_dump().items() if k != "outcome"
        }
    for name, payload in payloads.items():
        assert payload == payloads["executed"], f"{name} moved a non-outcome field"
    # The pinned constants: identical numbers everywhere, savings intact —
    # suppression is presentation-side (D5), never at computation.
    assert payloads["executed"]["time_saved_minutes"] == pytest.approx(
        FALLBACK_BASE_MINUTES + 54.0
    )