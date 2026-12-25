"""execute_remediation (Task 4.1, D14): the operation transaction.

+v: a valid APPROVED row writes one attempt under one operation.
-v: non-whitelisted action -> ToolError; missing/expired/action-mismatched
approval -> server-side failure; SUCCEEDED re-invocation short-circuits;
live EXECUTING conflicts; terminal operations never resurrect;
timeout/5xx -> UNKNOWN (never a blind retry); 4xx/connect failures ->
FAILED.
+v5 D1 (M1): every PRE-WRITE refusal settles the gate's write-ahead
operation row first — REJECTED for refusals, EXPIRED for a TTL lapse,
guarded no-op when the row is absent or past PENDING. Post-write paths
are unchanged (timeout -> UNKNOWN stays the reconcile queue's input).
+v5 D2 (M1 amplifier): the whitelist IS policy's ``_ACTION_WHITELIST``
(same object) — one list, policy owns it.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aiops_sentinel.config import Settings
from aiops_sentinel.store.operations import (
    attempt_count,
    finish_attempt,
    get_operation,
    get_operation_by_thread,
    last_attempt,
    open_attempt,
    transition_operation,
)
from aiops_sentinel.tools import handlers as handlers_mod
from aiops_sentinel.tools.handlers import execute_remediation
from aiops_sentinel.tools.models import ExecuteRemediationIn
from aiops_sentinel.tools.registry import ToolDeps, ToolError

from conftest import DEFAULT_THREAD


async def _pending_operations(db) -> int:
    cur = await db.execute(
        "SELECT COUNT(*) FROM operations WHERE status = 'PENDING'"
    )
    return (await cur.fetchone())[0]


def _call(action: str = "flush_cache", target: str = "person-api",
          approval_id: str = DEFAULT_THREAD) -> ExecuteRemediationIn:
    return ExecuteRemediationIn(action=action, target=target, approval_id=approval_id)


def _arm_ok(remote, action: str = "flush_cache", counter: int = 4) -> None:
    counter_key = "flush_count" if action == "flush_cache" else "reset_count"
    remote.route(
        "POST",
        f"/api/v1/remediation/{action}",
        lambda req: httpx.Response(
            200,
            json={
                "action": action,
                "applied_at": "2026-12-05T00:00:00.000Z",
                counter_key: counter,
            },
        ),
    )


async def _set_operation_status(db, op_id: str, status: str,
                                reconcile_json: str | None = None) -> None:
    await db.execute(
        "UPDATE operations SET status = ?, reconcile_json = ? WHERE operation_id = ?",
        (status, reconcile_json, op_id),
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Happy path (+v)
# ---------------------------------------------------------------------------


async def test_execute_valid_approved_row_writes_one_attempt_under_one_operation(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    _arm_ok(remote, "flush_cache", counter=4)

    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "EXECUTED"
    assert out.operation_id == op_id
    assert out.operation_status == "SUCCEEDED"
    assert out.duration_ms >= 0
    assert "person-api applied flush_cache@person-api" in out.detail

    # +v: exactly one attempt, under exactly one operation.
    assert await attempt_count(db, op_id) == 1
    attempt = out.attempt
    assert attempt["operation_id"] == op_id
    assert attempt["attempt_no"] == 1
    assert attempt["status"] == "SUCCEEDED"
    assert attempt["mode"] == "approved"  # approval 'approval' -> attempt 'approved'
    assert attempt["result"]["flush_count"] == 4
    # The attempt carries the FROZEN dry run — never caller-supplied.
    assert attempt["dry_run"]["preview"]["flush_count_before"] == 3
    assert attempt["dry_run"]["action"] == "flush_cache"

    op = await get_operation(db, op_id)
    assert op["status"] == "SUCCEEDED"
    assert op["settled_at"] is not None  # terminal -> settled
    assert remote.paths_called() == ["POST /api/v1/remediation/flush_cache"]


async def test_execute_auto_mode_maps_attempt_mode(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval(mode="auto", approved_by="policy")
    op_id = await seed_operation(thread)
    _arm_ok(remote)
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert out.attempt["mode"] == "auto"  # DDL vocabularies differ by design


async def test_write_ahead_executing_precedes_the_side_effect(
    seed_approval, seed_operation, remote, db, deps
):
    # D14: the operation is EXECUTING and the attempt row EXISTS before the
    # POST leaves — a crash between the two writes leaves provable ambiguity,
    # never a silent "pending".
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    seen: dict = {}

    async def inspecting(req: httpx.Request) -> httpx.Response:
        op = await get_operation(db, op_id)
        seen["operation_status"] = op["status"]
        seen["attempts"] = await attempt_count(db, op_id)
        return httpx.Response(200, json={"action": "flush_cache",
                                          "applied_at": "x", "flush_count": 4})

    remote.route("POST", "/api/v1/remediation/flush_cache", inspecting)
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert seen == {"operation_status": "EXECUTING", "attempts": 1}
    assert out.status == "EXECUTED"


# ---------------------------------------------------------------------------
# Server-side approval re-validation (-v)
# ---------------------------------------------------------------------------


async def test_execute_non_whitelisted_action_settles_row_rejected(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    # model_copy(update=...) skips validation — the boundary bypass the
    # handler's own whitelist re-check must catch (design: the whitelist
    # lives INSIDE execute_remediation).
    bypass = _call(approval_id=thread).model_copy(update={"action": "drop_table"})
    with pytest.raises(ToolError, match="not whitelisted"):
        await execute_remediation(bypass, deps)
    # v5 D1: the refusal was pre-write — the write-ahead row settles
    # REJECTED (terminal, settled_at stamped), never left PENDING behind.
    op = await get_operation(db, op_id)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None
    assert await _pending_operations(db) == 0
    assert await attempt_count(db, op_id) == 0
    assert remote.paths_called() == []


def test_handler_whitelist_is_the_policy_constant():
    # v5 D2 (M1 amplifier): ONE list — the handler's whitelist IS
    # policy's constant (same object), so gate/handler divergence is
    # structurally impossible. Both accept exactly the same action set.
    from aiops_sentinel import policy

    assert handlers_mod._ACTION_WHITELIST is policy._ACTION_WHITELIST
    assert set(handlers_mod._ACTION_WHITELIST) == {
        "flush_cache",
        "reset_pool",
    }
    assert not hasattr(handlers_mod, "_REMEDIATION_WHITELIST")


async def test_execute_missing_approval_is_server_side_failure(deps, db):
    # v5 D1: the settle with NO row is a provable no-op — zero rows
    # affected, nothing raised by the settle itself.
    with pytest.raises(ToolError, match="not found"):
        await execute_remediation(_call(approval_id="incident-nosuchrow"), deps)
    assert await _pending_operations(db) == 0


async def test_execute_missing_approval_settles_existing_row_rejected(
    seed_operation, db, deps
):
    # The gate's write-ahead row exists but the approval row does not —
    # the refusal settles it (REJECTED) rather than orphaning PENDING.
    await seed_operation(DEFAULT_THREAD)
    with pytest.raises(ToolError, match="not found"):
        await execute_remediation(_call(approval_id=DEFAULT_THREAD), deps)
    op = await get_operation_by_thread(db, DEFAULT_THREAD)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None
    assert await _pending_operations(db) == 0


async def test_execute_pending_approval_is_not_executable(
    seed_approval, seed_operation, db, deps
):
    thread = await seed_approval(status="PENDING")
    op_id = await seed_operation(thread)
    with pytest.raises(ToolError, match="not executable: status PENDING"):
        await execute_remediation(_call(approval_id=thread), deps)
    # v5 D1: pre-write refusal -> settled REJECTED, zero PENDING left.
    op = await get_operation(db, op_id)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None
    assert await _pending_operations(db) == 0


async def test_execute_rejected_approval_is_not_executable(
    seed_approval, seed_operation, db, deps
):
    thread = await seed_approval(status="REJECTED")
    op_id = await seed_operation(thread)
    with pytest.raises(ToolError, match="not executable: status REJECTED"):
        await execute_remediation(_call(approval_id=thread), deps)
    op = await get_operation(db, op_id)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None


async def test_execute_expired_approval_cannot_execute(
    seed_approval, seed_operation, remote, db, deps, ts
):
    # D4 rule 4: an expired approval can never execute — status still
    # APPROVED, but past expires_at. v5 D1: the TTL lapse settles the
    # write-ahead row EXPIRED (the approval lifecycle vocabulary).
    thread = await seed_approval(expires_at=ts(-60))
    op_id = await seed_operation(thread)
    _arm_ok(remote)
    with pytest.raises(ToolError, match="expired"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await attempt_count(db, op_id) == 0
    op = await get_operation(db, op_id)
    assert op["status"] == "EXPIRED"
    assert op["settled_at"] is not None
    assert await _pending_operations(db) == 0
    assert remote.paths_called() == []


async def test_execute_action_mismatch_is_refused(
    seed_approval, seed_operation, db, deps
):
    # The approval covers flush_cache; the invocation asks reset_pool.
    thread = await seed_approval(action="flush_cache")
    op_id = await seed_operation(thread, action="flush_cache")
    with pytest.raises(ToolError, match="action/target mismatch"):
        await execute_remediation(_call(action="reset_pool", approval_id=thread), deps)
    # v5 D1: design D1's named refusal — settles REJECTED.
    op = await get_operation(db, op_id)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None
    assert await _pending_operations(db) == 0


async def test_execute_target_mismatch_is_refused(
    seed_approval, seed_operation, db, deps
):
    thread = await seed_approval(target="person-api")
    op_id = await seed_operation(thread)
    with pytest.raises(ToolError, match="action/target mismatch"):
        await execute_remediation(_call(target="other-service", approval_id=thread), deps)
    op = await get_operation(db, op_id)
    assert op["status"] == "REJECTED"
    assert op["settled_at"] is not None


async def test_execute_missing_operation_row_is_refused_not_self_healed(
    seed_approval, db, deps
):
    # D14: the gate owns operation creation ("before any side effect"). The
    # tool never fabricates a frozen dry_run_json — a missing row is a
    # refusal, not an insert-if-absent. v5 D1: the settle here finds no
    # row — a provable no-op, the refusal ToolError stands.
    thread = await seed_approval()
    with pytest.raises(ToolError, match="policy_gate owns operation creation"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await get_operation_by_thread(db, thread) is None
    assert await _pending_operations(db) == 0


# ---------------------------------------------------------------------------
# Operation-record idempotency (D14)
# ---------------------------------------------------------------------------


async def test_execute_succeeded_short_circuits_with_recorded_result(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    # A settled success, as a prior invocation left it.
    await transition_operation(db, op_id, to_status="EXECUTING",
                               from_statuses=("PENDING",))
    attempt = await open_attempt(db, operation_id=op_id, thread_id=thread,
                                 mode="approved")
    await finish_attempt(db, attempt["attempt_id"], status="SUCCEEDED",
                         result={"flush_count": 4}, duration_ms=17)
    await transition_operation(db, op_id, to_status="SUCCEEDED",
                               from_statuses=("EXECUTING",))

    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "ALREADY_SUCCEEDED"
    assert out.operation_status == "SUCCEEDED"
    assert out.duration_ms == 17  # the recorded result, not a new call
    assert await attempt_count(db, op_id) == 1  # no new attempt
    assert remote.paths_called() == []  # no side effect
    assert out.attempt["attempt_no"] == 1
    assert out.attempt["result"]["flush_count"] == 4


async def test_execute_live_executing_is_a_conflict(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    await transition_operation(db, op_id, to_status="EXECUTING",
                               from_statuses=("PENDING",))
    with pytest.raises(ToolError, match="EXECUTING — live conflict"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await attempt_count(db, op_id) == 0
    assert remote.paths_called() == []
    # v5 D1: the settle's WHERE status='PENDING' guard makes this a
    # provable no-op — a LIVE row is never touched.
    op = await get_operation(db, op_id)
    assert op["status"] == "EXECUTING"
    assert op["settled_at"] is None


async def test_execute_unknown_without_verdict_refuses_blind_retry(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    await _set_operation_status(db, op_id, "UNKNOWN")
    with pytest.raises(ToolError, match="blind-retry"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await attempt_count(db, op_id) == 0
    # v5 D1: no-op guard — the UNKNOWN row stays for reconciliation.
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"


@pytest.mark.parametrize("status", ["REJECTED", "EXPIRED", "ACKNOWLEDGED"])
async def test_execute_terminal_operation_is_never_resurrected(
    status, seed_approval, seed_operation, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    await _set_operation_status(db, op_id, status)
    with pytest.raises(ToolError, match="terminal"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await attempt_count(db, op_id) == 0
    # v5 D1: no-op guard — an already-terminal row is never rewritten.
    assert (await get_operation(db, op_id))["status"] == status


async def test_execute_failed_retry_is_ttl_agnostic(
    seed_approval, seed_operation, remote, db, deps, ts
):
    # D14 /retry contract: "the approval TTL does not gate retries — the
    # operation record authorizes the retry, not the approval window".
    # A FAILED operation is definitive (no side effect occurred) -> retry-safe.
    thread = await seed_approval(expires_at=ts(-3600))  # expired an hour ago
    op_id = await seed_operation(thread)
    await transition_operation(db, op_id, to_status="EXECUTING",
                               from_statuses=("PENDING",))
    await finish_attempt(
        db,
        (await open_attempt(db, operation_id=op_id, thread_id=thread,
                            mode="approved"))["attempt_id"],
        status="FAILED", error="person-api rejected the action: 422",
        duration_ms=5,
    )
    await transition_operation(db, op_id, to_status="FAILED",
                               from_statuses=("EXECUTING",))
    _arm_ok(remote)

    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "EXECUTED"
    assert out.attempt["attempt_no"] == 2  # new attempt, SAME operation
    assert await attempt_count(db, op_id) == 2
    assert (await get_operation(db, op_id))["status"] == "SUCCEEDED"


async def test_execute_unknown_with_not_applied_verdict_retries(
    seed_approval, seed_operation, remote, db, deps, seed_attempt
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    await seed_attempt(op_id, status="FAILED", error="timeout mid-call")
    await _set_operation_status(
        db, op_id, "UNKNOWN",
        reconcile_json=json.dumps({"verdict": "not_applied", "evidence": {}}),
    )
    _arm_ok(remote)

    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "EXECUTED"
    assert out.attempt["attempt_no"] == 2
    assert await attempt_count(db, op_id) == 2


# ---------------------------------------------------------------------------
# Side-effect outcome mapping (D14: timeout -> UNKNOWN, never blind retry)
# ---------------------------------------------------------------------------


async def test_execute_timeout_is_unknown_and_blocks_blind_retry(
    seed_approval, seed_operation, remote, db, deps
):
    # v5 D1 regression guard: the timeout is a POST-WRITE path — the
    # outcome is unproven, so the row settles UNKNOWN (the reconcile
    # queue's input), never a pre-write terminal status.
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    async def slow(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2)  # >> TOOL_TIMEOUT_SECONDS=0.5
        return httpx.Response(200, json={})

    remote.route("POST", "/api/v1/remediation/flush_cache", slow)
    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    attempt = await last_attempt(db, op_id)
    assert attempt["status"] == "UNKNOWN"
    assert "unproven" in attempt["error"]
    assert "TOOL_TIMEOUT_SECONDS" in attempt["error"]

    # An immediate second invocation is refused: no verdict stored, no
    # blind retry — reconciliation is the only path out (D14).
    with pytest.raises(ToolError, match="blind-retry"):
        await execute_remediation(_call(approval_id=thread), deps)
    assert await attempt_count(db, op_id) == 1


async def test_execute_explicit_client_timeout_keeps_tool_budget_at_the_front(
    seed_approval, seed_operation, remote, db, retriever
):
    # v11 M-1: the api.py wiring shape — a client with an explicit timeout
    # strictly ABOVE the tool budget (0.7 > 0.5). The budget must be the
    # effective deadline: UNKNOWN names TOOL_TIMEOUT_SECONDS. (MockTransport
    # does not enforce client timers — that is the point: wait_for owns the
    # deadline; the ordering guarantee itself is pinned by the boot
    # validator, test_config.py.)
    settings = Settings(TOOL_TIMEOUT_SECONDS=0.5, HTTP_CLIENT_TIMEOUT_SECONDS=0.7)
    client = httpx.AsyncClient(
        transport=remote.transport(),
        timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS,
    )
    deps = ToolDeps(db=db, settings=settings, http=client, retriever=retriever)
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    async def slow(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2)  # >> TOOL_TIMEOUT_SECONDS=0.5
        return httpx.Response(200, json={})

    remote.route("POST", "/api/v1/remediation/flush_cache", slow)
    try:
        out = await execute_remediation(_call(approval_id=thread), deps)
    finally:
        await client.aclose()

    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    attempt = await last_attempt(db, op_id)
    assert "TOOL_TIMEOUT_SECONDS" in attempt["error"]


async def test_execute_client_read_timeout_is_unknown_reconcile_never_transport_fault(
    seed_approval, seed_operation, remote, db, deps
):
    # v11 M-1 defense: wherever a TimeoutException surfaces from the
    # client (real read stall, injected client), it settles UNKNOWN +
    # reconcile — never the generic "transport fault" wording, never the
    # pre-write "never reached" verdict. House idiom: the responder
    # RAISES (cf. the ConnectError sim at :507) — MockTransport does not
    # enforce client timers, so a slow sleep cannot produce a ReadTimeout
    # in-test; the raise simulates the exception httpx would deliver.
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    def stalled(req: httpx.Request):
        raise httpx.ReadTimeout("read timed out", request=req)

    remote.route("POST", "/api/v1/remediation/flush_cache", stalled)
    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    attempt = await last_attempt(db, op_id)
    assert "reconcile" in attempt["error"]
    assert "transport fault" not in attempt["error"]
    assert "never reached" not in attempt["error"]


async def test_execute_5xx_is_unknown_mutation_may_have_landed(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    remote.route(
        "POST", "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(500, json={"detail": "boom"}),
    )
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    assert "mid-flight" in (await last_attempt(db, op_id))["error"]


async def test_execute_4xx_is_definitive_failure(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    remote.route(
        "POST", "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(422, json={"detail": "nope"}),
    )
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert out.status == "FAILED"
    op = await get_operation(db, op_id)
    assert op["status"] == "FAILED"
    assert op["settled_at"] is not None
    attempt = await last_attempt(db, op_id)
    assert attempt["status"] == "FAILED"
    assert "422" in attempt["error"]
    # FAILED is retry-eligible: a second call proceeds (new attempt).
    remote.route(
        "POST", "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(200, json={"action": "flush_cache",
                                              "applied_at": "x", "flush_count": 4}),
    )
    out2 = await execute_remediation(_call(approval_id=thread), deps)
    assert out2.status == "EXECUTED"
    assert out2.attempt["attempt_no"] == 2


async def test_execute_connect_error_is_definitive_failure(
    seed_approval, seed_operation, remote, db, deps
):
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    def dead(req: httpx.Request):
        raise httpx.ConnectError("connection refused")

    remote.route("POST", "/api/v1/remediation/flush_cache", dead)
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert out.status == "FAILED"
    assert (await get_operation(db, op_id))["status"] == "FAILED"
    assert "never reached" in (await last_attempt(db, op_id))["error"]


async def test_execute_2xx_with_unparseable_body_is_executed(
    seed_approval, seed_operation, remote, db, deps
):
    # The mutation applied (2xx); the client could not record the result —
    # honest detail, not a fabricated one.
    thread = await seed_approval()
    await seed_operation(thread)
    remote.route(
        "POST", "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(200, text="<html>not json</html>"),
    )
    out = await execute_remediation(_call(approval_id=thread), deps)
    assert out.status == "EXECUTED"
    assert "not JSON" in out.detail