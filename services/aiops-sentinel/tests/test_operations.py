"""Task 5.4a/5.4c — the operations surface (D14): the read surface (list
with attempt summaries, detail with the full attempt history + stored
reconcile verdict, 404 on unknown ids) and the mutation surface (reconcile +
retry endpoints, the four crash-window lifecycle tests, endpoint guards, and
the six-outcome execute composition helper).

Harness: conftest's ``api_client`` (real route handlers, ASGITransport,
lifespan bypassed; slices wire ``app.state.tool_deps`` themselves). Rows are
seeded through the store functions the graph paths use; the reconcile
verdict is written through ``write_reconcile`` — the same writer the
reconcile endpoint uses. Zero mocks (D12): the reconcile/retry paths run the
REAL handlers against the REAL store through FakeRemote's MockTransport, and
the helper's EXECUTED/REJECTED outcomes drive the REAL graph through the
test_hitl harness (pause -> claim -> resume).
"""

from __future__ import annotations

import asyncio

import httpx

from aiops_sentinel import api
from aiops_sentinel.api import compose_execute_decision
from aiops_sentinel.graph.state import ExecuteRequest, ExecutionRecord
from aiops_sentinel.graph.workflow import DURABILITY
from aiops_sentinel.store.approvals import get_approval
from aiops_sentinel.store.operations import (
    attempt_count,
    get_operation,
    open_attempt,
    sweep_crash_window,
    write_reconcile,
)
from aiops_sentinel.tools.models import ExecuteRemediationIn
from aiops_sentinel.tools.registry import build_registry

from conftest import DEFAULT_THREAD, person_api_cache
from test_graph import arm_execute_routes
from test_hitl import _counts, approval_llm, approval_state, open_graph


def _thread(letter: str) -> str:
    """A distinct valid thread id per test row (incident-{fp16}-{uuid8})."""
    return f"incident-{letter * 16}-{letter * 8}"


def _wire(deps) -> None:
    """The mutation slice wires ``tool_deps`` onto the app (the api_client
    docstring's contract: slices wire what they need; state is reassigned
    per test, so no cross-test leakage)."""
    api.app.state.tool_deps = deps


# ---------------------------------------------------------------------------
# GET /api/v1/operations — list with attempt summaries
# ---------------------------------------------------------------------------


async def test_operations_list_summaries_and_status_filter(
    api_client, db, seed_approval, seed_operation, seed_attempt, ts
):
    """Each row carries OperationRecord's field set + the attempt summary:
    attempt_count (0 before any handler invocation) and mode from the
    AUTHORIZING approval row ('approval' | 'auto'). ?status= filters."""
    # Approved-mode operation WITH one finished attempt.
    op_a = await seed_operation(thread_id=_thread("a"), created_at=ts(-60))
    await seed_approval(thread_id=_thread("a"), mode="approval")
    await seed_attempt(op_a, thread_id=_thread("a"), status="FAILED")

    # Auto-mode UNKNOWN operation, no attempts yet (crash-window shape).
    op_b = await seed_operation(
        thread_id=_thread("b"), status="UNKNOWN", created_at=ts(-30)
    )
    await seed_approval(thread_id=_thread("b"), mode="auto")

    resp = await api_client.get("/api/v1/operations")
    assert resp.status_code == 200
    ops = resp.json()["operations"]
    assert len(ops) == 2
    # Newest first (created_at DESC — the dashboard's history order).
    assert [o["operation_id"] for o in ops] == [op_b, op_a]

    newest, oldest = ops[0], ops[1]
    assert newest["operation_id"] == op_b
    assert newest["status"] == "UNKNOWN"
    assert newest["mode"] == "auto"
    assert newest["attempt_count"] == 0
    assert oldest["operation_id"] == op_a
    assert oldest["mode"] == "approval"
    assert oldest["attempt_count"] == 1
    # OperationRecord's field set rides on every row.
    assert oldest["action"] == "flush_cache"
    assert oldest["dry_run"]["preview"]["flush_count_before"] == 3
    assert oldest["approval_ref"] == _thread("a")

    # The reconciliation queue's poll: ?status=UNKNOWN.
    unknown = (
        await api_client.get("/api/v1/operations", params={"status": "UNKNOWN"})
    ).json()["operations"]
    assert [o["operation_id"] for o in unknown] == [op_b]


# ---------------------------------------------------------------------------
# GET /api/v1/operations/{operation_id} — detail + full attempt history
# ---------------------------------------------------------------------------


async def test_operation_detail_attempts_and_reconcile(
    api_client, db, seed_operation, seed_attempt, ts
):
    """Detail = operation (reconcile fields ride on OperationRecord) + the
    full attempt list oldest-first, each an ExecutionRecord. The stored
    reconcile verdict is the one write_reconcile recorded."""
    op_id = await seed_operation()
    first = await seed_attempt(op_id, status="FAILED", error="connect refused")
    second = await seed_attempt(op_id, status="SUCCEEDED", result={"ok": True})
    verdict = {
        "applied": False,
        "evidence": {"probe": "cache flush_count unchanged"},
    }
    await write_reconcile(db, op_id, verdict=verdict)

    resp = await api_client.get(f"/api/v1/operations/{op_id}")
    assert resp.status_code == 200
    body = resp.json()

    operation = body["operation"]
    assert operation["operation_id"] == op_id
    assert operation["status"] == "PENDING"  # write_reconcile never touches status
    assert operation["reconcile"] == verdict
    assert operation["reconciled_at"]
    assert operation["dry_run"]["action"] == "flush_cache"

    attempts = body["attempts"]
    assert len(attempts) == 2
    # Oldest first, 1-based attempt_no (D14).
    assert [a["attempt_no"] for a in attempts] == [1, 2]
    assert attempts[0]["execution_id"] == first["attempt_id"]
    assert attempts[0]["status"] == "FAILED"
    # The attempt row's error column does NOT ride on ExecutionRecord —
    # the record shape is frozen; errors stay on the attempt row.
    assert "error" not in attempts[0]
    assert attempts[1]["status"] == "SUCCEEDED"
    assert attempts[1]["result"] == {"ok": True}
    # Every attempt validates as the ExecutionRecord shape.
    for attempt in attempts:
        ExecutionRecord.model_validate(attempt)


async def test_operation_detail_unknown_id_404(api_client):
    """Unknown operation id -> 404 (design: "unknown id -> 404")."""
    resp = await api_client.get("/api/v1/operations/op-doesnotexist")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Task 5.4c — the four D14 crash-window tests
# ---------------------------------------------------------------------------


async def test_crash_window_sweep_then_reconcile_not_applied_then_retry_attempt2(
    api_client, db, remote, deps, seed_approval, seed_operation, ts
):
    """The crash window end to end: a process death mid-side-effect leaves
    EXECUTING + a STARTED attempt; the boot sweep marks BOTH UNKNOWN; the
    operator's reconcile proves not_applied (the target's counter never
    moved); retry then runs attempt 2 under the SAME operation and settles
    SUCCEEDED. A second retry is refused — a settled operation never
    double-executes."""
    thread = _thread("c")
    op_id = await seed_operation(thread_id=thread, status="EXECUTING")
    await seed_approval(thread_id=thread)
    # The crashed invocation's attempt: opened, never finished (STARTED).
    await open_attempt(db, operation_id=op_id, thread_id=thread, mode="approved")

    swept_ops, swept_attempts = await sweep_crash_window(db)
    assert (swept_ops, swept_attempts) == (1, 1)
    row = await get_operation(db, op_id)
    assert row["status"] == "UNKNOWN"
    assert row["settled_at"] is None  # UNKNOWN is not terminal

    # Reconcile: the frozen baseline (3) vs the live counter (3) — the
    # mutation never landed.
    _wire(deps)
    remote.route(
        "GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=3)
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "not_applied"
    assert body["operation"]["status"] == "UNKNOWN"  # stays; retry-eligible now
    assert body["evidence"]["flush_count_before"] == 3
    assert body["evidence"]["live"]["flush_count"] == 3
    assert body["reconciled_at"]

    # Retry: attempt 2 under the same operation, through the REAL handler.
    remote.route(
        "POST",
        "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(
            200, json={"applied": True, "applied_at": ts(0)}
        ),
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 200
    body = resp.json()
    assert body["operation"]["operation_id"] == op_id  # SAME operation
    assert body["operation"]["status"] == "SUCCEEDED"
    assert body["attempt"]["attempt_no"] == 2
    assert body["attempt"]["status"] == "SUCCEEDED"
    assert await attempt_count(db, op_id) == 2

    # The settled operation is never retried again — no double execution.
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 409


async def test_crash_window_timeout_reconcile_retry_attempt2_under_same_operation(
    api_client, db, settings, remote, deps, seed_approval, seed_operation, ts
):
    """The timeout twin of the crash window: the side effect exceeds
    TOOL_TIMEOUT_SECONDS -> the handler records UNKNOWN on BOTH attempt and
    operation (never FAILED — the outcome is unproven); reconcile proves
    not_applied; retry lands attempt 2 under the same operation."""
    thread = _thread("t")
    op_id = await seed_operation(thread_id=thread)  # PENDING — first execution
    await seed_approval(thread_id=thread)  # APPROVED, live TTL

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)  # > TOOL_TIMEOUT_SECONDS (0.5 in settings)
        return httpx.Response(200, json={"applied": True})

    remote.route("POST", "/api/v1/remediation/flush_cache", slow)
    result = await build_registry()["execute_remediation"].handler(
        ExecuteRemediationIn(
            action="flush_cache", target="person-api", approval_id=thread
        ),
        deps,
    )
    assert result.status == "UNKNOWN"  # the timeout mapping, never FAILED
    row = await get_operation(db, op_id)
    assert row["status"] == "UNKNOWN"

    _wire(deps)
    remote.route(
        "GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=3)
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 200
    assert resp.json()["verdict"] == "not_applied"

    remote.route(
        "POST",
        "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(
            200, json={"applied": True, "applied_at": ts(0)}
        ),
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 200
    body = resp.json()
    assert body["operation"]["operation_id"] == op_id
    assert body["operation"]["status"] == "SUCCEEDED"
    assert body["attempt"]["attempt_no"] == 2  # attempt 2, same operation
    assert await attempt_count(db, op_id) == 2


async def test_reconcile_proves_applied_settles_without_second_attempt(
    api_client, db, remote, deps, seed_approval, seed_operation, seed_attempt
):
    """Reconcile applied=True is the ONLY path out of UNKNOWN: the operation
    settles SUCCEEDED (settled_at stamped) with the attempt count UNCHANGED,
    and retry is then refused — a proven-applied action never re-executes."""
    thread = _thread("p")
    op_id = await seed_operation(thread_id=thread, status="UNKNOWN")
    await seed_approval(thread_id=thread)
    await seed_attempt(op_id, thread_id=thread, status="FAILED", error="connect refused")

    _wire(deps)
    remote.route(
        "GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=9)
    )  # 9 > baseline 3 — the mutation landed
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "applied"
    assert body["operation"]["status"] == "SUCCEEDED"
    assert body["operation"]["settled_at"]
    assert await attempt_count(db, op_id) == 1  # NO second attempt

    # The proven-applied action is never executed again.
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 409


async def test_idempotent_short_circuit_succeeded_never_reinvoked(
    api_client, db, remote, deps, seed_approval, seed_operation, seed_attempt
):
    """The handler's idempotent short-circuit: re-invoking a SUCCEEDED
    operation answers ALREADY_SUCCEEDED with the recorded attempt attached —
    no new attempt row, no mutation call. The retry endpoint refuses it too."""
    thread = _thread("s")
    op_id = await seed_operation(thread_id=thread, status="SUCCEEDED")
    await seed_approval(thread_id=thread)
    await seed_attempt(op_id, thread_id=thread, status="SUCCEEDED", result={"applied": True})

    result = await build_registry()["execute_remediation"].handler(
        ExecuteRemediationIn(
            action="flush_cache", target="person-api", approval_id=thread
        ),
        deps,
    )
    assert result.status == "ALREADY_SUCCEEDED"
    assert result.operation_status == "SUCCEEDED"
    assert result.attempt["attempt_no"] == 1  # the recorded attempt, attached
    assert await attempt_count(db, op_id) == 1
    assert "POST /api/v1/remediation/flush_cache" not in remote.paths_called()

    _wire(deps)
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 409  # SUCCEEDED is not retry-eligible


# ---------------------------------------------------------------------------
# Task 5.4c — endpoint guards (no 5xx for bad input; refusals are 404/409)
# ---------------------------------------------------------------------------


async def test_reconcile_guards_unknown_id_404_and_non_unknown_409(
    api_client, db, seed_operation
):
    """Unknown id -> 404; a non-UNKNOWN operation -> 409 naming the current
    status (terminal rows are never resurrected — D14)."""
    resp = await api_client.post("/api/v1/operations/op-doesnotexist/reconcile")
    assert resp.status_code == 404

    op_id = await seed_operation()  # PENDING
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 409
    assert "PENDING" in resp.json()["detail"]


async def test_retry_guards_unknown_id_eligibility_and_authorization(
    api_client, db, seed_approval, seed_operation
):
    """Unknown id -> 404. Refusals (all 409): a non-eligible status
    (PENDING), an eligible status WITHOUT retry-eligibility proof (UNKNOWN
    with no stored not_applied verdict — never a blind retry), and an
    eligible operation whose authorization fails (approval row absent, or
    not APPROVED/AUTO_APPROVED)."""
    resp = await api_client.post("/api/v1/operations/op-doesnotexist/retry")
    assert resp.status_code == 404

    # PENDING — not eligible.
    op_pending = await seed_operation(thread_id=_thread("g1"))
    await seed_approval(thread_id=_thread("g1"))
    resp = await api_client.post(f"/api/v1/operations/{op_pending}/retry")
    assert resp.status_code == 409
    assert "PENDING" in resp.json()["detail"]

    # UNKNOWN without a stored not_applied verdict — never blind-retry.
    op_unknown = await seed_operation(thread_id=_thread("g2"), status="UNKNOWN")
    await seed_approval(thread_id=_thread("g2"))
    resp = await api_client.post(f"/api/v1/operations/{op_unknown}/retry")
    assert resp.status_code == 409
    assert "not_applied" in resp.json()["detail"]

    # FAILED (eligible) but the approval row is absent.
    op_noauth = await seed_operation(thread_id=_thread("g3"), status="FAILED")
    resp = await api_client.post(f"/api/v1/operations/{op_noauth}/retry")
    assert resp.status_code == 409
    assert "authorization" in resp.json()["detail"]

    # FAILED (eligible) but the approval is not executable.
    op_rejected = await seed_operation(thread_id=_thread("g4"), status="FAILED")
    await seed_approval(thread_id=_thread("g4"), status="REJECTED")
    resp = await api_client.post(f"/api/v1/operations/{op_rejected}/retry")
    assert resp.status_code == 409
    assert "authorization" in resp.json()["detail"]


async def test_retry_not_gated_by_approval_ttl(
    api_client, db, remote, deps, ts, seed_approval, seed_operation
):
    """D14: the approval TTL gates FIRST execution only. A retry under an
    expired-but-APPROVED authorization proceeds — the operation record
    authorizes the retry, not the approval window."""
    thread = _thread("l")
    op_id = await seed_operation(thread_id=thread, status="FAILED")
    await seed_approval(
        thread_id=thread, status="APPROVED", expires_at=ts(-60)
    )  # expired long ago
    _wire(deps)
    remote.route(
        "POST",
        "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(
            200, json={"applied": True, "applied_at": ts(0)}
        ),
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 200
    body = resp.json()
    assert body["operation"]["status"] == "SUCCEEDED"
    assert body["attempt"]["attempt_no"] == 1  # the operation's first attempt


async def test_reconcile_action_without_declared_handler_200_unknown(
    api_client, db, deps, seed_operation, seed_approval
):
    """An action with no declared reconcile handler (never a whitelisted
    mutation in production — the guard shape) reconciles to applied=None:
    200 with verdict "unknown", the operation STAYS UNKNOWN, and the
    dashboard flag stands. Never invented proof (F1)."""
    thread = _thread("h")
    op_id = await seed_operation(
        thread_id=thread, action="reboot_node", status="UNKNOWN"
    )
    await seed_approval(thread_id=thread, action="reboot_node")
    _wire(deps)
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "unknown"
    assert body["operation"]["status"] == "UNKNOWN"
    assert "reason" in body["evidence"]


# ---------------------------------------------------------------------------
# Task 5.4c — the six-outcome execute composition helper (NO route; 5.5
# wires POST /api/v1/execute to it). EXECUTED/REJECTED drive the REAL graph
# through the test_hitl harness; the claim-miss outcomes never touch the
# graph, so they pass graph=None (the helper's contract: resume ONLY on a
# landed claim).
# ---------------------------------------------------------------------------


async def test_execute_helper_executed_via_real_graph(db, settings, http, remote):
    """Pause at the gate -> compose with approved=True: the claim lands, the
    graph resumes, the handler executes -> EXECUTED with the recorded
    attempt attached and the row decided by the operator."""
    arm_execute_routes(remote, action="reset_pool")
    ctx = open_graph(db, settings, http, approval_llm())
    graph, cfg = await ctx.__aenter__()
    try:
        out = await graph.ainvoke(approval_state(), config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out  # the gate paused
        resp = await compose_execute_decision(
            db,
            graph,
            ExecuteRequest(
                thread_id=DEFAULT_THREAD, approved=True, approved_by="operator@test"
            ),
        )
        assert resp.status == "EXECUTED"
        assert resp.operation_status == "SUCCEEDED"
        assert resp.operation_id
        assert resp.execution is not None
        assert resp.execution.attempt_no == 1
        assert resp.execution.status == "SUCCEEDED"
        assert await _counts(db) == (1, 1, 1)
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["status"] == "APPROVED"
        assert row["approved_by"] == "operator@test"
    finally:
        await ctx.__aexit__(None, None, None)


async def test_execute_helper_rejected_via_real_graph(db, settings, http, remote):
    """Pause at the gate -> compose with approved=False: the claim lands as
    REJECTED, the gate reads the ROW and rejects -> REJECTED with NO
    execution row and NO mutation call — the incident is untouched."""
    arm_execute_routes(remote, action="reset_pool")
    ctx = open_graph(db, settings, http, approval_llm())
    graph, cfg = await ctx.__aenter__()
    try:
        out = await graph.ainvoke(approval_state(), config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out
        resp = await compose_execute_decision(
            db,
            graph,
            ExecuteRequest(
                thread_id=DEFAULT_THREAD,
                approved=False,
                approved_by="operator@test",
                note="maintenance window",
            ),
        )
        assert resp.status == "REJECTED"
        assert resp.operation_status == "REJECTED"
        assert resp.execution is None
        assert await _counts(db) == (1, 1, 0)  # no attempt row
        assert "POST /api/v1/remediation/reset_pool" not in remote.paths_called()
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["status"] == "REJECTED"
        assert row["approved_by"] == "operator@test"
    finally:
        await ctx.__aexit__(None, None, None)


async def test_execute_helper_expired_claim_miss_settles_row_and_operation(
    db, ts, seed_approval, seed_operation
):
    """Claim miss on a PENDING row past TTL: the claim itself enforced the
    expiry (D4 rule 3); the follow-up read settles the row EXPIRED AND the
    operation EXPIRED in lockstep. Nothing is resumed."""
    thread = _thread("x")
    op_id = await seed_operation(thread_id=thread)  # PENDING
    await seed_approval(
        thread_id=thread, status="PENDING", expires_at=ts(-60), decided_at=None
    )
    resp = await compose_execute_decision(
        db,
        None,
        ExecuteRequest(thread_id=thread, approved=True, approved_by="operator@test"),
    )
    assert resp.status == "EXPIRED"
    assert resp.operation_id == op_id
    assert resp.operation_status == "EXPIRED"
    row = await get_approval(db, thread)
    assert row["status"] == "EXPIRED"
    assert row["decided_at"]  # settled — retention-prunable
    op = await get_operation(db, op_id)
    assert op["status"] == "EXPIRED"


async def test_execute_helper_already_decided_second_decision_never_lands(
    db, seed_approval, seed_operation
):
    """Claim miss on a decided row: ALREADY_DECIDED — a second decision can
    never land (D9). The graph is NOT resumed (graph=None proves it: the
    helper never touches it on a miss)."""
    thread = _thread("d")
    op_id = await seed_operation(thread_id=thread)  # PENDING operation
    await seed_approval(thread_id=thread, status="APPROVED")  # claim misses
    resp = await compose_execute_decision(
        db,
        None,
        ExecuteRequest(thread_id=thread, approved=True, approved_by="operator@test"),
    )
    assert resp.status == "ALREADY_DECIDED"
    assert resp.operation_id == op_id
    assert resp.operation_status == "PENDING"  # the operation's truth rides along


async def test_execute_helper_already_decided_succeeded_attaches_recorded_attempt(
    db, seed_approval, seed_operation, seed_attempt
):
    """The idempotent short-circuit at the endpoint surface: a re-decision
    against an already-SUCCEEDED operation answers ALREADY_DECIDED with the
    recorded attempt attached — no second handler invocation."""
    thread = _thread("e")
    op_id = await seed_operation(thread_id=thread, status="SUCCEEDED")
    await seed_approval(thread_id=thread, status="APPROVED")
    await seed_attempt(op_id, thread_id=thread, status="SUCCEEDED", result={"applied": True})
    resp = await compose_execute_decision(
        db,
        None,
        ExecuteRequest(thread_id=thread, approved=True, approved_by="operator@test"),
    )
    assert resp.status == "ALREADY_DECIDED"
    assert resp.operation_status == "SUCCEEDED"
    assert resp.execution is not None
    assert resp.execution.attempt_no == 1
    assert await attempt_count(db, op_id) == 1


async def test_execute_helper_not_found_no_approval_row(db):
    """No approval row for the thread -> NOT_FOUND (never a 5xx, never a
    resume of a thread that never paused)."""
    resp = await compose_execute_decision(
        db,
        None,
        ExecuteRequest(
            thread_id="incident-" + "0" * 16 + "-deadbeef",
            approved=True,
            approved_by="operator@test",
        ),
    )
    assert resp.status == "NOT_FOUND"
    assert resp.operation_id is None


async def test_execute_helper_in_progress_live_execution_never_doubled(
    db, seed_approval, seed_operation
):
    """A live EXECUTING operation behind a decided approval -> IN_PROGRESS:
    no second handler invocation starts (D14 idempotency-conflict path)."""
    thread = _thread("i")
    op_id = await seed_operation(thread_id=thread, status="EXECUTING")
    await seed_approval(thread_id=thread, status="APPROVED")
    resp = await compose_execute_decision(
        db,
        None,
        ExecuteRequest(thread_id=thread, approved=True, approved_by="operator@test"),
    )
    assert resp.status == "IN_PROGRESS"
    assert resp.operation_id == op_id
    assert resp.operation_status == "EXECUTING"