"""approval-expiry-settlement — the approval sweep suite.

Task 1.1 (this file, section 1) PINS the langgraph interrupt-introspection
surface the sweep's parked detection rides (design D2): against the
INSTALLED langgraph 1.2.25, ``graph.aget_state(config)`` exposes pending
interrupts on a thread parked at ``interrupt()`` via
``snapshot.tasks[i].interrupts``. This is the plan's one memory-derived
assumption — it is pinned here BEFORE any sweep code depends on it. If this
surface ever differs, D2's fallback heuristic (row terminal AND checkpoint
present AND no execution record => parked) replaces the detection helper;
the fallback is recorded in the pin test's docstring below so the record
lives with the pin.

Section 2 is task 2.1 (settle, recover, skip, idempotence against an
injected clock); section 3 is task 2.2 (the full-loopback lifespan boot
and the sweep loop's fault containment). Tasks 2.3/3.2 grow sections 4+
(the late-click contract and the expired-thread ROI proof).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langgraph.types import Command

from aiops_sentinel import api
from aiops_sentinel.api import _approval_sweep_loop, lifespan
from aiops_sentinel.approval_sweep import run_approval_sweep
from aiops_sentinel.config import get_settings
from aiops_sentinel.graph.state import LLMCitation
from aiops_sentinel.graph.workflow import DURABILITY
from aiops_sentinel.store.approvals import (
    claim_approval,
    expire_pending_approval,
    get_approval,
)
from aiops_sentinel.store.operations import get_operation_by_thread, transition_operation

from conftest import DEFAULT_THREAD
from test_graph import arm_execute_routes, rca_output, run_graph, seed_chunk
from test_graph import StubLLM
from test_hitl import _op_status, approval_llm, approval_state, open_graph, _pause


# ---------------------------------------------------------------------------
# 1. Task 1.1 — the aget_state interrupt-introspection pin (D2)
# ---------------------------------------------------------------------------
#
# D2 FALLBACK (recorded per the task note, NOT needed while the pin holds):
# if ``aget_state`` stops exposing ``tasks[*].interrupts``, parked detection
# falls back to: approval row terminal (EXPIRED/ACKNOWLEDGED) AND a
# checkpoint exists for the thread AND no execution record for the
# operation — i.e. settled but never finished.


async def test_pin_parked_thread_exposes_pending_interrupt(db, settings, http, remote) -> None:
    """A thread parked at the gate's interrupt(): ``aget_state`` returns a
    snapshot whose tasks carry the pending interrupt, with the payload the
    API surfaces. The sweep's parked predicate rides exactly this."""
    arm_execute_routes(remote, action="reset_pool")  # the gate needs live telemetry
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        snap = await graph.aget_state(cfg)
        assert len(snap.tasks) == 1, "the paused gate is the only pending task"
        interrupts = snap.tasks[0].interrupts
        assert interrupts, "the parked gate exposes its pending interrupt"
        payload = interrupts[0].value
        assert payload["thread_id"] == DEFAULT_THREAD
        assert payload["action"]  # ApprovalInterruptPayload fields ride
    finally:
        await ctx.__aexit__(None, None, None)


async def test_pin_terminal_thread_exposes_no_interrupt(db, settings, http, remote) -> None:
    """A thread that ran to END (the AUTO path completes in one invoke) has
    NO pending interrupts — the sweep's skip condition. A completed graph
    must never be resumed again."""
    cid = await seed_chunk(db, meta={"manual_triage_base_minutes": 120})
    arm_execute_routes(remote, action="flush_cache")
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9, citations=[LLMCitation(ref=cid, quote="cache exhausted")]
        )
    )
    await run_graph(db, settings, http, llm)  # runs to END
    async with open_graph(db, settings, http, llm) as (graph, cfg):
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks), (
            "a terminal thread exposes no interrupts — sweep must skip it"
        )


async def test_pin_unknown_thread_snapshot_is_empty(db, settings, http, remote) -> None:
    """A thread id never invoked: ``aget_state`` answers with a snapshot
    carrying NO interrupts and raises nothing — the sweep queries rows, not
    checkpoints, but a stale row whose checkpoint was pruned must not blow
    up the sweep."""
    async with open_graph(db, settings, http, approval_llm()) as (graph, cfg):
        snap = await graph.aget_state(
            {"configurable": {"thread_id": "never-invoked-thread"}}
        )
        assert not any(t.interrupts for t in snap.tasks)


# ---------------------------------------------------------------------------
# 2. Task 2.1 — settle, recover, skip, idempotence (injected clock)
# ---------------------------------------------------------------------------


async def test_sweep_settles_expired_pending_and_recovers(
    db, settings, http, remote, ts
) -> None:
    """The full D1 arc in one pass: a PENDING row past TTL (injected clock —
    the row's real expires_at is now+TTL, the sweep's clock is later) gets
    settled (row EXPIRED, operation EXPIRED) AND its parked thread recovered
    — resumed through the defensive path to END, handler never invoked."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        result = await run_approval_sweep(db, graph, now_text=ts(7200))
        assert result == {"settled": 1, "resumed": 1, "skipped": 0, "failed": 0}
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["status"] == "EXPIRED"
        assert row["decided_at"] is not None  # settled — retention-prunable
        assert await _op_status(db) == "EXPIRED"
        # The thread ran to END through the defensive path — no interrupt left.
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks)
        # The handler NEVER ran: no remediation call on the wire.
        assert not any("remediation" in p for p in remote.paths_called())
    finally:
        await ctx.__aexit__(None, None, None)


async def test_sweep_recovers_already_expired_row(
    db, settings, http, remote
) -> None:
    """The demo-zombie shape: the row was ALREADY EXPIRED before the sweep
    ran (a late click's claim-miss path stamped it in an earlier life) while
    the thread stayed parked. Pass 1 finds nothing; pass 2 recovers. Aged
    via raw UPDATE — the live helpers cannot stamp a decided-then-parked
    row (conftest's documented exception for aged/crash-artifact rows)."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        await db.execute(
            "UPDATE approval_requests SET status = 'EXPIRED', decided_at = ? "
            "WHERE thread_id = ?",
            ("2026-12-25T00:00:00.000Z", DEFAULT_THREAD),
        )
        await db.commit()
        result = await run_approval_sweep(db, graph)
        assert result == {"settled": 0, "resumed": 1, "skipped": 0, "failed": 0}
        assert (await get_approval(db, DEFAULT_THREAD))["status"] == "EXPIRED"
        assert await _op_status(db) == "EXPIRED"  # the defensive path expired it
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks)
        assert not any("remediation" in p for p in remote.paths_called())
    finally:
        await ctx.__aexit__(None, None, None)


async def test_sweep_recovers_acknowledged_row(
    db, settings, http, remote
) -> None:
    """D6: acknowledge never resumes — the sweep is the ONLY resumer, and an
    acknowledged-but-parked thread would otherwise be a new zombie. The row
    and operation are already ACKNOWLEDGED (acknowledge_core's lockstep);
    the defensive path's operation transition MISSES (from PENDING only) and
    the ACKNOWLEDGED statuses survive untouched."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        # Mirror acknowledge_core exactly: row claim + lockstep operation.
        assert await claim_approval(
            db, DEFAULT_THREAD, to_status="ACKNOWLEDGED", approved_by="ack@test"
        )
        op_thread = await _op_status(db)
        assert op_thread == "PENDING"
        from aiops_sentinel.store.operations import get_operation_by_thread

        op = await get_operation_by_thread(db, DEFAULT_THREAD)
        await transition_operation(
            db, op["operation_id"], to_status="ACKNOWLEDGED",
            from_statuses=("PENDING",),
        )
        result = await run_approval_sweep(db, graph)
        assert result == {"settled": 0, "resumed": 1, "skipped": 0, "failed": 0}
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["status"] == "ACKNOWLEDGED"  # the sweep never re-decides
        assert row["approved_by"] == "ack@test"  # the human's ack survives
        assert await _op_status(db) == "ACKNOWLEDGED"  # defensive miss, guarded
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks)
        assert not any("remediation" in p for p in remote.paths_called())
    finally:
        await ctx.__aexit__(None, None, None)


async def test_sweep_skips_live_pending_and_terminal_threads(
    db, settings, http, remote
) -> None:
    """Two skips in one run: a LIVE PENDING row (TTL intact — the sweep must
    not preempt a pending human decision) keeps its thread parked and
    untouched; a terminal thread behind an EXPIRED row is skipped without a
    resume (no interrupts on the snapshot)."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        # (a) live PENDING row: default clock, TTL intact.
        result = await run_approval_sweep(db, graph)
        assert result == {"settled": 0, "resumed": 0, "skipped": 0, "failed": 0}
        assert (await get_approval(db, DEFAULT_THREAD))["status"] == "PENDING"
        snap = await graph.aget_state(cfg)
        assert any(t.interrupts for t in snap.tasks)  # still parked

        # (b) terminal thread behind a settled row: mark the row EXPIRED
        # (raw — aged/crash-artifact shape), the thread is still parked here,
        # so FIRST resume it to END, THEN sweep: the row is selected but the
        # thread exposes no interrupts -> skip, no resume.
        await claim_approval(
            db, DEFAULT_THREAD, to_status="REJECTED", approved_by="op@test"
        )
        await graph.ainvoke(
            Command(resume={"approved": False, "approved_by": "op@test"}),
            config=cfg,
            durability=DURABILITY,
        )
        # The row is now REJECTED (out of recover scope) — age it into the
        # EXPIRED shape to prove the terminal-thread skip specifically.
        await db.execute(
            "UPDATE approval_requests SET status = 'EXPIRED' WHERE thread_id = ?",
            (DEFAULT_THREAD,),
        )
        await db.commit()
        result = await run_approval_sweep(db, graph)
        assert result == {"settled": 0, "resumed": 0, "skipped": 1, "failed": 0}
        assert (await get_approval(db, DEFAULT_THREAD))["status"] == "EXPIRED"
    finally:
        await ctx.__aexit__(None, None, None)


async def test_sweep_rerun_is_idempotent(db, settings, http, remote, ts) -> None:
    """The second pass finds NOTHING to do: no PENDING past TTL remains, the
    recovered thread ran to END (selected row, skipped — no interrupt). Row
    and operation statuses are byte-stable across runs."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        first = await run_approval_sweep(db, graph, now_text=ts(7200))
        assert first == {"settled": 1, "resumed": 1, "skipped": 0, "failed": 0}
        row1 = await get_approval(db, DEFAULT_THREAD)
        op1 = await _op_status(db)

        second = await run_approval_sweep(db, graph, now_text=ts(7200))
        assert second == {"settled": 0, "resumed": 0, "skipped": 1, "failed": 0}

        row2 = await get_approval(db, DEFAULT_THREAD)
        assert row2["status"] == row1["status"] == "EXPIRED"
        assert row2["decided_at"] == row1["decided_at"]  # untouched
        assert await _op_status(db) == op1 == "EXPIRED"
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# 3. Task 2.2 — the full-loopback lifespan boot + fault containment
# ---------------------------------------------------------------------------
#
# The suite has never entered lifespan (ASGITransport bypasses it), so the
# boot wiring — preflight, the REAL compiled graph, the RAG build, the
# startup sweep, the periodic task's cancel-and-reap — is pinned here
# against REAL surfaces only (D12): a loopback HTTP server stands in for
# omlx/openwindow, the cli_env env-bridge pattern (test_api_contract.py)
# points the shared get_settings() at the fixture's tmp store, and no
# internals are patched or mocked anywhere.


def _start_loopback(model_id: str) -> tuple[ThreadingHTTPServer, str, list[str]]:
    """A real loopback HTTP surface: ``GET /v1/models`` serves exactly one
    id (the preflight contract — preflight owns its httpx client, so the
    loopback is the only seam), everything else answers 404 (openwindow's
    read surface is deliberately absent: the RAG build degrades per source,
    the ROI write-back checks status and never raises). Records every
    request path so the test can prove the handler NEVER ran. stdlib
    http.server on a daemon thread; the caller shuts it down."""
    paths: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # silence per-request stderr noise
            return

        def _reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            paths.append(f"GET {self.path}")
            if self.path == "/v1/models":
                self._reply(200, json.dumps({"data": [{"id": model_id}]}).encode())
            else:
                self._reply(404, json.dumps({"detail": "loopback: route absent"}).encode())

        def do_POST(self) -> None:
            paths.append(f"POST {self.path}")
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._reply(404, json.dumps({"detail": "loopback: route absent"}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", paths


async def test_lifespan_startup_sweep_settles_zombie_thread(
    db, settings, http, remote, monkeypatch, ts
) -> None:
    """The full boot wiring against real surfaces: a restart over a store
    holding the demo-zombie shape (EXPIRED row + parked thread) settles it
    during the STARTUP pass — before any request is served. Preflight rides
    the loopback /v1/models; the RAG build degrades (openwindow absent);
    the graph is the REAL compile over the REAL QwenStructuredLLM — the
    resume never calls the LLM (the defensive path reads the ROW). Exit
    proves the periodic task (default interval — still sleeping) was
    cancelled and reaped before the store closed."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        # The zombie shape: the row was settled in an earlier life, the
        # thread stayed parked. Raw UPDATE — the live helpers cannot stamp
        # a decided-then-parked row (conftest's documented exception).
        stamped = ts(-3600)
        await db.execute(
            "UPDATE approval_requests SET status = 'EXPIRED', decided_at = ? "
            "WHERE thread_id = ?",
            (stamped, DEFAULT_THREAD),
        )
        await db.commit()
    finally:
        # Exit the harness graph FIRST — the lifespan opens its own saver
        # over the same checkpoint file; one writer at a time.
        await ctx.__aexit__(None, None, None)

    server, base, paths = _start_loopback(settings.QWEN_MODEL)
    try:
        # The cli_env env-bridge pattern (test_api_contract.py): lifespan
        # and CLI share ONE cached get_settings() — point it at the
        # fixture's tmp store and the loopback, clearing before AND after.
        monkeypatch.setenv("SENTINEL_STATE_DB_PATH", str(settings.STATE_DB_PATH))
        monkeypatch.setenv("SENTINEL_QWEN_MODEL", settings.QWEN_MODEL)
        monkeypatch.setenv("SENTINEL_QWEN_BASE_URL", f"{base}/v1")
        monkeypatch.setenv("SENTINEL_OPENWINDOW_URL", base)
        monkeypatch.setenv("SENTINEL_PERSON_API_URL", base)
        get_settings.cache_clear()
        try:
            async with lifespan(api.app):
                # The startup pass already ran inside __aenter__ — the
                # zombie thread ran to END through the defensive path.
                snap = await api.app.state.graph.aget_state(
                    {"configurable": {"thread_id": DEFAULT_THREAD}}
                )
                assert not any(t.interrupts for t in snap.tasks), (
                    "the startup sweep resumed the parked thread to END"
                )
                row = await get_approval(db, DEFAULT_THREAD)
                assert row["status"] == "EXPIRED"
                assert row["decided_at"] == stamped  # the sweep never re-decides
                assert await _op_status(db) == "EXPIRED"  # guarded transition landed
                # The handler NEVER ran: no remediation call reached the
                # wire — the loopback only ever saw preflight, the degraded
                # RAG read, and (if the row carried an incident id) the
                # status-checked ROI write-back.
                assert not any("remediation" in p for p in paths)
        finally:
            get_settings.cache_clear()
    finally:
        server.shutdown()
        server.server_close()


async def test_sweep_loop_outlives_raising_passes(db, caplog) -> None:
    """Fault containment (design, Risks): a genuinely closed store — a REAL
    aiosqlite fault (ValueError: cannot operate on a closed database), not
    a mocked raiser — makes every pass raise at its first query. The loop
    logs and LIVES (a background task fault never takes the app down), and
    shutdown cancellation reaps it cleanly."""
    await db.close()  # the real fault: every execute raises from here on
    # graph=None is honest here: the store query raises BEFORE the graph
    # is ever touched — containing the fault must not need the graph.
    task = asyncio.create_task(_approval_sweep_loop(db, None, 0.05))
    try:
        with caplog.at_level(logging.WARNING, logger="aiops_sentinel.api"):
            await asyncio.sleep(0.25)  # several raising passes
        assert not task.done(), "the loop must outlive raising passes"
        assert any(
            "approval sweep failed" in rec.getMessage() for rec in caplog.records
        ), "each raising pass must be logged"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


# ---------------------------------------------------------------------------
# 4. Task 2.3 — the late-click contract after sweep settlement
# ---------------------------------------------------------------------------


async def test_late_decision_after_sweep_settlement_never_resumes(
    db, settings, http, remote, api_client, ts
) -> None:
    """The contract at the real endpoint: the sweep settles the row AND
    resumes the thread to END; a decision arriving AFTER that (the
    dashboard's late click) hits the claim-miss path against the settled
    row — 200 ALREADY_DECIDED with the row's EXPIRED status riding — and
    the REAL graph wired onto app.state is never touched: thread stays at
    END, the row is byte-stable, the wire does not move. The claim's WHERE
    (PENDING AND past-TTL-impossible) is what makes this airtight — the
    late click can neither decide nor resume."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        result = await run_approval_sweep(db, graph, now_text=ts(7200))
        assert result == {"settled": 1, "resumed": 1, "skipped": 0, "failed": 0}
        row_before = await get_approval(db, DEFAULT_THREAD)
        paths_before = list(remote.paths_called())

        # The REAL endpoint with the REAL graph wired — "never resumes" is
        # proven by the wire and the row, not by a None graph.
        api.app.state.graph = graph
        resp = await api_client.post(
            "/api/v1/execute",
            json={
                "thread_id": DEFAULT_THREAD,
                "approved": True,
                "approved_by": "late@test",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ALREADY_DECIDED"
        assert "already EXPIRED" in body["detail"]  # the row's truth rides
        assert body["operation_status"] == "EXPIRED"  # the op record's truth

        # Byte-stable: nothing re-decided, nothing re-settled.
        row_after = await get_approval(db, DEFAULT_THREAD)
        assert row_after == row_before
        assert row_after["approved_by"] != "late@test"  # the late click wrote nothing
        # The thread is STILL at END — no interrupt, no re-run.
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks)
        # No new wire activity: the handler never ran — twice over.
        assert remote.paths_called() == paths_before
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# 5. Task 3.2 — the ROI write-back carries the honest outcome end-to-end
# ---------------------------------------------------------------------------


async def test_sweep_resumed_thread_writes_back_expired_outcome(
    db, settings, http, remote, ts
) -> None:
    """End-to-end through the COMPILED graph: an aged, expired approval is
    settled and its parked thread resumed by the sweep; the defensive path
    routes to finalize, which stamps ``outcome: "expired"`` — and the ROI
    write-back carries it with ``tool_seconds: 0`` (nothing ever ran) and a
    REAL agent_seconds (the analysis work was real; only the savings
    headline is suppressed, D5). The timing is aged consistently so the
    split is unambiguous and clock-jitter-free: received 75s ago, row
    created 70s ago, expired 60s ago -> wait ~70s, wall ~75s, agent ~5s."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(
        db, settings, http, approval_llm(),
        state={**approval_state(), "received_at": ts(-75)},
    )
    try:
        # Age the row consistently (raw UPDATE — the documented exception:
        # live helpers cannot stamp a decided-then-parked row).
        await db.execute(
            "UPDATE approval_requests SET created_at = ?, expires_at = ? "
            "WHERE thread_id = ?",
            (ts(-70), ts(-60), DEFAULT_THREAD),
        )
        await db.commit()

        result = await run_approval_sweep(db, graph)
        assert result == {"settled": 1, "resumed": 1, "skipped": 0, "failed": 0}

        # The thread ran to END through the defensive path; the row and its
        # operation are settled in lockstep.
        snap = await graph.aget_state(cfg)
        assert not any(t.interrupts for t in snap.tasks)
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["status"] == "EXPIRED"
        assert await _op_status(db) == "EXPIRED"

        # The ROI write-back on the wire — the honest lifecycle story.
        roi_posts = [
            r for r in remote.requests
            if r.method == "POST" and r.url.path == "/api/v1/incidents/42/roi"
        ]
        assert len(roi_posts) == 1, "exactly one ROI write-back fired"
        roi = json.loads(roi_posts[0].content)["roi"]
        assert roi["outcome"] == "expired"
        assert roi["tool_seconds"] == 0.0  # nothing ever ran
        assert 1.0 <= roi["agent_seconds"] <= 60.0  # real analysis time, not zeroed
        assert roi["approval_wait_seconds"] == pytest.approx(70.0, abs=10.0)
        assert roi["time_saved_minutes"] > 0  # D5: the formula never zeroes
        # The state's own report records the CHECKED write-back.
        assert snap.values["roi"]["outcome"] == "expired"
        assert snap.values["roi"]["writeback_status"] == "ok"
    finally:
        await ctx.__aexit__(None, None, None)