"""The approval sweep — settle expired rows, recover parked threads
(approval-expiry-settlement D1/D3).

The disease this cures: an approval row's TTL passing settles NOTHING on
its own. The claim SQL can never land post-TTL (``expires_at > now``), the
claim-miss paths resume nothing, and the thread stays parked at the gate's
interrupt forever — an orphaned checkpoint, an incident stuck at NEW, a
dashboard that never tells the truth about the incident's end. The only
writers that could resume a thread are the execute endpoint (claims a LIVE
row — impossible post-TTL) and acknowledge (explicitly never resumes).

The cure is a resumer, NOT a second lifecycle writer (D1's rejected
alternatives): the sweep resumes a settled thread with a synthetic
negative decision, and everything downstream is existing behavior — the
gate's defensive path (graph/nodes.py) reads the ROW, sees a
non-APPROVED/REJECTED status, expires the operation (guarded transition),
and routes to finalize. The sweep never decides; the row decides, exactly
as on every other path.

Two passes per run:

1. SETTLE — PENDING rows past TTL (``expires_at <= now``, the claim's own
   clock boundary): ``expire_pending_approval`` marks the row, the guarded
   operation transition expires the operation. A concurrent claim that
   lands first moves the row out of PENDING and the marking misses — the
   claim path owns that thread's resume, so the sweep leaves it alone.
2. RECOVER — EXPIRED and ACKNOWLEDGED rows (D6: acknowledge never resumes,
   so skipping it would mint new zombies) whose thread still shows a
   pending interrupt via ``aget_state`` (pinned against langgraph 1.2.25,
   tests/test_approval_sweep.py task 1.1): resume with
   ``{"approved": False, "approved_by": "system:approval-sweep", note}``
   in the execute endpoint's call shape, ``durability=DURABILITY``.
   Terminal threads (no interrupts — ran to END, or checkpoint pruned)
   are skipped; a resume that raises is logged and the sweep continues —
   one poisoned thread must not block the rest.

Idempotence is structural: pass 2 selects on ROW status and the checkpoint
question, never on sweep history — a re-run finds nothing to settle (no
PENDING past TTL remains) and nothing parked (resumed threads ran to END).
"""

from __future__ import annotations

import logging

import aiosqlite
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from .graph.workflow import DURABILITY
from .store.approvals import (
    expire_pending_approval,
    list_expired_pending_approvals,
    list_thread_recovery_candidates,
)
from .store.db import utc_now_text
from .store.operations import get_operation_by_thread, transition_operation

log = logging.getLogger("aiops_sentinel.approval_sweep")

# The synthetic decision's identity (design D1). NOT a human, NOT a claim —
# the row's terminal status is what the gate reads; this only satisfies
# ApprovalDecision's shape at the interrupt boundary.
SWEEP_DECISION_BY = "system:approval-sweep"

# Honest per-status notes: the resume note explains WHY a negative decision
# arrived without a human — the row's own story, not a canned one.
_SETTLE_NOTE = "TTL expired — no decision within window"
_ACK_NOTE = "acknowledged — no execution authorized"


async def run_approval_sweep(
    db: aiosqlite.Connection,
    graph: CompiledStateGraph,
    *,
    now_text: str | None = None,
) -> dict[str, int]:
    """One sweep pass: settle expired PENDING rows, then recover
    settled-but-parked threads. Returns the run's counts
    (``settled``/``resumed``/``skipped``/``failed``) for the caller's log
    line. Never raises for a per-row problem — the caller's catch-all
    (lifespan) guards the whole pass."""
    now = now_text or utc_now_text()
    settled = resumed = skipped = failed = 0

    # --- pass 1: settle expired PENDING rows ----------------------------
    for row in await list_expired_pending_approvals(db, now_text=now):
        thread_id = row["thread_id"]
        marked = await expire_pending_approval(db, thread_id, now_text=now)
        if not marked:
            # A concurrent claim moved the row out of PENDING between the
            # query and the guarded UPDATE — the claim path owns the resume;
            # the sweep touches nothing further.
            log.info(
                "approval sweep: thread %s settled by a concurrent claim — skipped",
                thread_id,
            )
            skipped += 1
            continue
        op = await get_operation_by_thread(db, thread_id)
        if op is not None:
            # Guarded — a miss means another writer settled the operation
            # first (e.g. a resume already ran the defensive path).
            await transition_operation(
                db, op["operation_id"], to_status="EXPIRED",
                from_statuses=("PENDING",),
            )
        settled += 1
        log.info(
            "approval sweep: settled thread %s (row expired, operation %s)",
            thread_id, op["operation_id"] if op else "none",
        )

    # --- pass 2: recover settled-but-parked threads -----------------------
    for row in await list_thread_recovery_candidates(db):
        thread_id = row["thread_id"]
        try:
            snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
            if not any(task.interrupts for task in snap.tasks):
                # Terminal (ran to END) or checkpoint pruned — nothing to
                # resume; the row is already terminal, the lifecycle is done.
                skipped += 1
                continue
            note = _ACK_NOTE if row["status"] == "ACKNOWLEDGED" else _SETTLE_NOTE
            await graph.ainvoke(
                Command(
                    resume={
                        "approved": False,
                        "approved_by": SWEEP_DECISION_BY,
                        "note": note,
                    }
                ),
                config={"configurable": {"thread_id": thread_id}},
                durability=DURABILITY,  # the module constant, never retyped
            )
        except Exception as exc:  # noqa: BLE001 — one bad thread, not the sweep
            failed += 1
            log.warning(
                "approval sweep: resume of thread %s raised (%r) — row stays "
                "settled, thread will retry next pass",
                thread_id, exc,
            )
            continue
        resumed += 1
        log.info(
            "approval sweep: resumed parked thread %s (row %s) — defensive "
            "path settles it through finalize",
            thread_id, row["status"],
        )

    return {"settled": settled, "resumed": resumed, "skipped": skipped, "failed": failed}