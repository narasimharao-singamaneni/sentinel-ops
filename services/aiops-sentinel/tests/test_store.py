"""Task 5.1 — store CRUD pins (D9 writer split, D14 lifecycle, D4 retention).

Covers the Task 5.1 additions on top of the 4.1 subsets: list queries, the
guarded decision claim + EXPIRED marking, the startup crash-window sweep,
the retention prunes (attempts/approvals/operations), and the D4
checkpoint-thread prune. Seeding goes through the SAME store functions the
graph paths use (conftest), so a test's seeded state is structurally
identical to production state — except where a test needs an aged or
crash-artifact row the live helpers cannot stamp (those are raw INSERTs,
called out inline).

D12 discipline: the saver is a constructor argument on a tmp file — no
patching anywhere in this suite.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest
import pytest_asyncio
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from aiops_sentinel.store.approvals import (
    claim_approval,
    expire_pending_approval,
    get_approval,
    insert_approval_if_absent,
    list_approvals,
    list_expired_pending_approvals,
    list_thread_recovery_candidates,
    prune_approvals,
)
from aiops_sentinel.store.db import parse_utc, utc_now_text
from aiops_sentinel.store.operations import (
    finish_attempt,
    list_attempts,
    list_execution_rows,
    list_operations,
    open_attempt,
    prune_attempts,
    prune_checkpoint_threads,
    prune_operations,
    sweep_crash_window,
    transition_operation,
)

DAY = 86400


def _thread(letter: str) -> str:
    """D4-scheme-shaped thread id: incident-{fp16}-{uuid8}."""
    return f"incident-{letter * 16}-{letter}{'0' * 7}"


@pytest_asyncio.fixture
async def saver(tmp_path):
    """A real AsyncSqliteSaver on a tmp file — constructor-injected, the
    D12 way. Production points it at the SAME sentinel.sqlite the app store
    uses (D4); the prune takes both as arguments, so the test wiring is the
    production wiring."""
    conn = await aiosqlite.connect(str(tmp_path / "checkpoints.sqlite"))
    s = AsyncSqliteSaver(conn)
    yield s
    await conn.close()


async def _put_checkpoint(saver: AsyncSqliteSaver, thread_id: str, *, ts_text: str | None = None) -> None:
    """Write one checkpoint on a thread — the store-level stand-in for a
    parked graph. ``ts`` overridden to age the thread for the prune tests
    (pregel stamps ``datetime.now(timezone.utc).isoformat()``; the prune
    parses it back, so offset-bearing ISO is the honest shape)."""
    cp = empty_checkpoint()
    if ts_text is not None:
        cp["ts"] = ts_text
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    await saver.aput(config, cp, {"source": "input", "step": -1}, {})


def _cfg(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}


def _aged_iso(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------
# Insert-if-absent — one row, never mutated (Task 5.1's +v and -v)
# ---------------------------------------------------------------------------


async def test_insert_approval_if_absent_twice_yields_one_row(db, ts):
    thread = _thread("b")
    first = await insert_approval_if_absent(
        db, thread_id=thread, incident_fp="b" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.9, mode="approval", status="PENDING",
        created_at=ts(-60), expires_at=ts(1800),
    )
    assert first is True
    second = await insert_approval_if_absent(
        db, thread_id=thread, incident_fp="b" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.1, mode="approval", status="PENDING",
        created_at=ts(0), expires_at=ts(9999),
    )
    assert second is False
    row = await get_approval(db, thread)
    assert row["confidence"] == 0.9  # first write stands, second never lands


async def test_reinsert_never_resurrects_or_resets(db, ts):
    """Task 5.1's -v: the DO UPDATE variant fails here. It would (a) reset
    ``expires_at`` to a fresh TTL on every gate re-execution — making the
    EXPIRED path dead code — and (b) resurrect decided rows, overwriting
    the audit trail (``decided_at``, ``approved_by``). DO NOTHING pins
    both properties."""
    # (a) expiry is not reset by a re-insert
    thread = _thread("c")
    expired_at = ts(-30)  # already past TTL at insert time
    assert await insert_approval_if_absent(
        db, thread_id=thread, incident_fp="c" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.9, mode="approval", status="PENDING",
        created_at=ts(-60), expires_at=expired_at,
    )
    assert not await insert_approval_if_absent(
        db, thread_id=thread, incident_fp="c" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.9, mode="approval", status="PENDING",
        created_at=ts(0), expires_at=ts(1800),
    )
    row = await get_approval(db, thread)
    assert row["expires_at"] == expired_at  # the EXPIRED path stays live
    # The TTL is enforced by the claim itself (D4 rule 3) — an expired row
    # cannot be claimed.
    assert not await claim_approval(db, thread, to_status="APPROVED",
                                    approved_by="op@test")

    # (b) decided rows are never resurrected by a re-insert
    decided = _thread("d")
    assert await insert_approval_if_absent(
        db, thread_id=decided, incident_fp="d" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.9, mode="approval", status="PENDING",
        created_at=ts(-60), expires_at=ts(1800),
    )
    assert await claim_approval(db, decided, to_status="REJECTED",
                                approved_by="op1@test", note="no")
    assert not await insert_approval_if_absent(
        db, thread_id=decided, incident_fp="d" * 16, service="person-api",
        action="flush_cache", target="person-api", risk_class="high",
        confidence=0.9, mode="approval", status="PENDING",
        created_at=ts(0), expires_at=ts(1800), approved_by="hacker@test",
    )
    row = await get_approval(db, decided)
    assert row["status"] == "REJECTED"  # terminal, not resurrected
    assert row["approved_by"] == "op1@test"  # audit trail intact


async def test_insert_operation_if_absent_resolves_same_operation(db, seed_operation, ts):
    """D14: replays resolve to the SAME operation — the gate re-executes
    idempotently, one thread yields at most one operation."""
    thread = _thread("e")
    op1 = await seed_operation(thread_id=thread)
    op2 = await seed_operation(thread_id=thread)
    assert op1 == op2
    row = await list_operations(db, statuses=("PENDING",))
    assert [r["operation_id"] for r in row] == [op1]


# ---------------------------------------------------------------------------
# The guarded decision claim + EXPIRED marking (Interfaces, verbatim)
# ---------------------------------------------------------------------------


async def test_claim_lands_on_live_pending(db, seed_approval, ts):
    thread = _thread("f")
    await seed_approval(thread_id=thread, status="PENDING",
                        created_at=ts(-60), expires_at=ts(1800))
    claimed = await claim_approval(
        db, thread, to_status="APPROVED", approved_by="dash@test", note="lgtm"
    )
    assert claimed is True
    row = await get_approval(db, thread)
    assert row["status"] == "APPROVED"
    assert row["approved_by"] == "dash@test"
    assert row["note"] == "lgtm"
    assert row["decided_at"] is not None


async def test_claim_rejects_decided_and_expired_rows(db, seed_approval, ts):
    decided = _thread("g")
    await seed_approval(thread_id=decided)  # default status APPROVED
    assert not await claim_approval(db, decided, to_status="REJECTED",
                                    approved_by="x@test")
    expired = _thread("h")
    await seed_approval(thread_id=expired, status="PENDING",
                        created_at=ts(-3600), expires_at=ts(-60))
    assert not await claim_approval(db, expired, to_status="APPROVED",
                                    approved_by="x@test")


async def test_expire_marks_only_expired_pending(db, seed_approval, ts):
    expired = _thread("i")
    await seed_approval(thread_id=expired, status="PENDING",
                        created_at=ts(-3600), expires_at=ts(-60))
    assert await expire_pending_approval(db, expired) is True
    row = await get_approval(db, expired)
    assert row["status"] == "EXPIRED"
    assert row["decided_at"] is not None  # settled — retention-prunable

    live = _thread("j")
    await seed_approval(thread_id=live, status="PENDING",
                        created_at=ts(-60), expires_at=ts(1800))
    assert await expire_pending_approval(db, live) is False

    decided = _thread("k")
    await seed_approval(thread_id=decided)  # APPROVED
    assert await expire_pending_approval(db, decided) is False


async def test_acknowledge_claim_uses_the_same_statement(db, seed_approval, ts):
    """Interfaces F3: acknowledge runs the same guarded conditional claim
    (PENDING -> ACKNOWLEDGED WHERE ... expires_at in the future); the acker
    lands in ``approved_by`` — there is no separate column."""
    thread = _thread("l")
    await seed_approval(thread_id=thread, status="PENDING",
                        created_at=ts(-60), expires_at=ts(1800))
    claimed = await claim_approval(
        db, thread, to_status="ACKNOWLEDGED", approved_by="ack@test",
        note="fixed by hand",
    )
    assert claimed is True
    row = await get_approval(db, thread)
    assert row["status"] == "ACKNOWLEDGED"
    assert row["approved_by"] == "ack@test"
    assert row["note"] == "fixed by hand"


# ---------------------------------------------------------------------------
# Sweep scope queries (approval-expiry-settlement task 1.3)
# ---------------------------------------------------------------------------


async def test_list_expired_pending_ttl_boundary_and_status_pin(db, seed_approval, ts):
    """The settle scope: PENDING past TTL — and the boundary MATCHES the
    claim's clock (claim lands on ``expires_at > now``, so ``== now`` is
    already a miss and the sweep settles it). Every decided status is
    pinned out of the WHERE."""
    aged = _thread("s")
    await seed_approval(thread_id=aged, status="PENDING",
                        created_at=ts(-3600), expires_at=ts(-60))
    boundary = _thread("t")
    await seed_approval(thread_id=boundary, status="PENDING",
                        created_at=ts(-3600), expires_at=ts(-60))
    live = _thread("u")
    await seed_approval(thread_id=live, status="PENDING",
                        created_at=ts(-60), expires_at=ts(1800))
    decided = _thread("v")
    await seed_approval(thread_id=decided)  # APPROVED
    auto = _thread("w")
    await seed_approval(thread_id=auto, status="AUTO_APPROVED",
                        expires_at=ts(-60))  # aged, but AUTO_APPROVED
    rejected = _thread("x")
    await seed_approval(thread_id=rejected, status="REJECTED",
                        expires_at=ts(-60))

    now = ts(-60)  # injected clock — the boundary row's exact expires_at
    selected = await list_expired_pending_approvals(db, now_text=now)
    ids = {r["thread_id"] for r in selected}
    assert ids == {aged, boundary}  # expires_at <= now, PENDING only


async def test_list_thread_recovery_candidates_scope(db, seed_approval, ts):
    """The recover scope (D6): EXPIRED and ACKNOWLEDGED only. PENDING stays
    out (the settle pass owns it); APPROVED/REJECTED resumes belong to the
    execute endpoint's claim path; AUTO_APPROVED executes inline."""
    expired = _thread("y")
    await seed_approval(thread_id=expired, status="EXPIRED",
                        created_at=ts(-300), decided_at=ts(-200))
    acked = _thread("z")
    await seed_approval(thread_id=acked, status="ACKNOWLEDGED",
                        created_at=ts(-200), decided_at=ts(-100),
                        approved_by="ack@test")
    pending = _thread("aa")
    await seed_approval(thread_id=pending, status="PENDING",
                        created_at=ts(-150), expires_at=ts(1800))
    approved = _thread("ab")
    await seed_approval(thread_id=approved)  # APPROVED
    auto = _thread("ac")
    await seed_approval(thread_id=auto, status="AUTO_APPROVED")

    selected = await list_thread_recovery_candidates(db)
    assert [r["thread_id"] for r in selected] == [expired, acked]  # oldest first


# ---------------------------------------------------------------------------
# List queries (the read endpoints' primitives)
# ---------------------------------------------------------------------------


async def test_list_approvals_status_filter_and_order(db, seed_approval, ts):
    old, mid, newest = _thread("m"), _thread("n"), _thread("o")
    await seed_approval(thread_id=mid, status="APPROVED", created_at=ts(-200))
    await seed_approval(thread_id=old, status="PENDING", created_at=ts(-300),
                        expires_at=ts(1800))
    await seed_approval(thread_id=newest, status="EXPIRED",
                        created_at=ts(-100), decided_at=ts(-50))
    everything = await list_approvals(db)
    assert [r["thread_id"] for r in everything] == [old, mid, newest]
    pending = await list_approvals(db, statuses=("PENDING",))
    assert [r["thread_id"] for r in pending] == [old]
    history = await list_approvals(db, statuses=("REJECTED", "EXPIRED",
                                                 "ACKNOWLEDGED"))
    assert [r["thread_id"] for r in history] == [newest]


async def test_list_operations_status_filter_newest_first(db, seed_operation, ts):
    pending = _thread("p")
    settled = _thread("q")
    op_p = await seed_operation(thread_id=pending, created_at=ts(-200))
    op_q = await seed_operation(thread_id=settled, created_at=ts(-100),
                                status="SUCCEEDED", decided_at=ts(-150))
    await db.execute(
        "UPDATE operations SET settled_at = ? WHERE operation_id = ?",
        (ts(-150), op_q),
    )
    await db.commit()
    newest_first = await list_operations(db)
    assert [r["operation_id"] for r in newest_first] == [op_q, op_p]
    unknown_only = await list_operations(db, statuses=("UNKNOWN",))
    assert unknown_only == []
    succeeded = await list_operations(db, statuses=("SUCCEEDED",))
    assert [r["operation_id"] for r in succeeded] == [op_q]


async def test_list_execution_rows_join_and_filters(db, seed_operation, ts):
    thread = _thread("r")
    op = await seed_operation(thread_id=thread, action="reset_pool",
                              created_at=ts(-120))
    first = await open_attempt(db, operation_id=op, thread_id=thread,
                               mode="approved")
    await finish_attempt(db, first["attempt_id"], status="SUCCEEDED",
                         result={"applied": True}, duration_ms=42)
    second = await open_attempt(db, operation_id=op, thread_id=thread,
                                mode="approved")  # attempt_no 2, STARTED
    other = await seed_operation(thread_id=_thread("s"))
    await open_attempt(db, operation_id=other, thread_id=_thread("s"),
                       mode="auto")

    rows = await list_execution_rows(db, operation_id=op)
    assert [r["attempt_no"] for r in rows] == [2, 1]  # newest first
    joined = rows[-1]
    assert joined["incident_fp"] == "f" * 16  # conftest seeds the fp
    assert joined["action"] == "reset_pool"
    assert joined["model"]
    assert joined["mode"] == "approved"

    succeeded = await list_execution_rows(db, status="SUCCEEDED")
    assert [r["attempt_id"] for r in succeeded] == [first["attempt_id"]]

    started = await list_execution_rows(db, status="STARTED")
    assert len(started) == 2  # op's attempt 2 + other's attempt 1

    since_future = await list_execution_rows(db, since=ts(3600))
    assert since_future == []
    recent = await list_execution_rows(db, since=ts(-300))
    assert len(recent) == 3


async def test_list_attempts_ascending(db, seed_operation):
    thread = _thread("t")
    op = await seed_operation(thread_id=thread)
    await open_attempt(db, operation_id=op, thread_id=thread, mode="approved")
    await open_attempt(db, operation_id=op, thread_id=thread, mode="approved")
    rows = await list_attempts(db, op)
    assert [r["attempt_no"] for r in rows] == [1, 2]


# ---------------------------------------------------------------------------
# Startup sweep (D14)
# ---------------------------------------------------------------------------


async def test_sweep_crash_window_executing_to_unknown(db, seed_operation, ts):
    crashed = await seed_operation(thread_id=_thread("u"), status="EXECUTING",
                                   decided_at=ts(-60))
    attempt = await open_attempt(db, operation_id=crashed,
                                 thread_id=_thread("u"), mode="approved")
    healthy = await seed_operation(thread_id=_thread("v"))
    assert await transition_operation(
        db, healthy, to_status="SUCCEEDED", from_statuses=("PENDING",)
    )

    ops, attempts = await sweep_crash_window(db)
    assert (ops, attempts) == (1, 1)

    row = await list_operations(db, statuses=("UNKNOWN",))
    assert [r["operation_id"] for r in row] == [crashed]
    assert row[0]["settled_at"] is None  # UNKNOWN is not terminal
    attempts_left = await list_attempts(db, crashed)
    assert attempts_left[0]["status"] == "UNKNOWN"
    assert attempts_left[0]["attempt_id"] == attempt["attempt_id"]

    # Idempotent: a second sweep finds nothing to move.
    assert await sweep_crash_window(db) == (0, 0)
    healthy_row = await list_operations(db, statuses=("SUCCEEDED",))
    assert [r["operation_id"] for r in healthy_row] == [healthy]


# ---------------------------------------------------------------------------
# Retention prunes — aged rows only (Task 5.1's +v)
# ---------------------------------------------------------------------------


async def test_prune_approvals_aged_only(db, seed_approval, ts):
    aged = _thread("w")
    aged_pending = _thread("x")
    fresh = _thread("y")
    await seed_approval(thread_id=aged, created_at=ts(-8 * DAY))
    # The literal DDL reading prunes aged PENDING rows too — D4's PENDING
    # protection covers the checkpoint THREAD, not the row (flagged in the
    # task Note; the row prune bounds the protection, after which the
    # thread ages out on the no-row path of the thread prune).
    await seed_approval(thread_id=aged_pending, status="PENDING",
                        created_at=ts(-8 * DAY), expires_at=ts(1800))
    await seed_approval(thread_id=fresh, created_at=ts(-3 * DAY))
    deleted = await prune_approvals(db, retention_days=7)
    assert deleted == 2
    remaining = await list_approvals(db)
    assert [r["thread_id"] for r in remaining] == [fresh]


async def test_prune_attempts_aged_started_at_only(db, seed_operation, ts):
    thread = _thread("z")
    op = await seed_operation(thread_id=thread)
    # open_attempt stamps started_at=now — an aged row needs a raw insert
    # (the live helpers cannot stamp the past).
    await db.execute(
        "INSERT INTO execution_attempts "
        "(attempt_id, operation_id, attempt_no, thread_id, mode, status, "
        " started_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("att-aged", op, 1, thread, "approved", "SUCCEEDED", ts(-8 * DAY)),
    )
    await db.commit()
    fresh = await open_attempt(db, operation_id=op, thread_id=thread,
                               mode="approved")
    deleted = await prune_attempts(db, retention_days=7)
    assert deleted == 1
    rows = await list_attempts(db, op)
    assert [r["attempt_id"] for r in rows] == [fresh["attempt_id"]]


async def test_prune_operations_settled_at_only(db, seed_operation, ts):
    aged = await seed_operation(thread_id=_thread("1"), status="SUCCEEDED",
                                created_at=ts(-30 * DAY))
    await db.execute(
        "UPDATE operations SET settled_at = ? WHERE operation_id = ?",
        (ts(-8 * DAY), aged),
    )
    unsettled = await seed_operation(thread_id=_thread("2"))  # PENDING
    executing = await seed_operation(thread_id=_thread("3"),
                                     status="EXECUTING")
    recent = await seed_operation(thread_id=_thread("4"), status="SUCCEEDED",
                                  created_at=ts(-2 * DAY))
    await db.execute(
        "UPDATE operations SET settled_at = ? WHERE operation_id = ?",
        (ts(-1 * DAY), recent),
    )
    await db.commit()
    deleted = await prune_operations(db, retention_days=7)
    assert deleted == 1  # only the aged settled row
    remaining = await list_operations(db)
    assert {r["operation_id"] for r in remaining} == {unsettled, executing,
                                                      recent}


# ---------------------------------------------------------------------------
# D4 checkpoint-thread prune
# ---------------------------------------------------------------------------


async def test_thread_prune_never_touches_pending(db, saver, seed_approval, ts):
    """A PENDING approval is a live human decision — its checkpoint stays
    intact and resumable no matter what the checkpoint's own ts says."""
    thread = _thread("5")
    await seed_approval(thread_id=thread, status="PENDING",
                        created_at=ts(-60), expires_at=ts(1800))
    await _put_checkpoint(saver, thread, ts_text=_aged_iso(8))
    # (production runs this AFTER saver.setup() — adelete_thread never
    # self-setups, langgraph#8549; aput above already set the saver up)
    deleted = await prune_checkpoint_threads(db, saver, days=7)
    assert deleted == 0
    tup = await saver.aget_tuple(_cfg(thread))
    assert tup is not None  # intact — the resume contract still holds


async def test_thread_prune_drops_settled_aged_thread(db, saver, seed_approval, ts):
    thread = _thread("6")
    await seed_approval(thread_id=thread, status="APPROVED",
                        created_at=ts(-8 * DAY), decided_at=ts(-7 * DAY))
    await _put_checkpoint(saver, thread)
    deleted = await prune_checkpoint_threads(db, saver, days=7)
    assert deleted == 1
    assert await saver.aget_tuple(_cfg(thread)) is None


async def test_thread_prune_rowless_threads_age_from_checkpoint_ts(db, saver):
    """A thread with no approval row (crashed before the gate) can never
    resume into a decision — pruned on the same age basis, from its own
    latest checkpoint ts."""
    aged, fresh = _thread("7"), _thread("8")
    await _put_checkpoint(saver, aged, ts_text=_aged_iso(8))
    await _put_checkpoint(saver, fresh, ts_text=_aged_iso(0.01))
    deleted = await prune_checkpoint_threads(db, saver, days=7)
    assert deleted == 1
    assert await saver.aget_tuple(_cfg(aged)) is None
    assert await saver.aget_tuple(_cfg(fresh)) is not None


# ---------------------------------------------------------------------------
# Timestamp convention (v9 m5) — one writer, one parser, no naive leakage
# ---------------------------------------------------------------------------


def test_parse_utc_normalizes_naive_input_to_utc():
    """A naive stamp (no offset) is normalized to UTC per the storage
    convention — never returned naive: comparing it against an aware cutoff
    TypeErrors the whole call (the v9 m5 crash that killed the telemetry
    tool on one naive wire timestamp)."""
    naive = parse_utc("2026-12-19T10:30:00")
    aware = parse_utc("2026-12-19T10:30:00Z")
    assert naive.tzinfo is not None
    assert naive == aware
    # The comparison class that used to TypeError now works:
    assert naive <= datetime.now(timezone.utc) + timedelta(hours=1)


def test_parse_utc_roundtrips_the_single_writer():
    """The one writer's output parses back aware — the format/parser pair
    stays closed (design Data Storage: one format, one writer)."""
    assert parse_utc(utc_now_text()).tzinfo is not None