"""Task 5.3 — HITL: interrupt, the D9 claim protocol, gate purity, and the
restart-resume headline proof (design Testing Philosophy).

The claim protocol's shape (design, verbatim): /api/v1/execute claims the
approval row (the SOLE decision writer) and resumes ONLY when the claim
landed; the gate NEVER writes the decision — on resume it reads the ROW and
the row decides. These tests stand in for the endpoint by calling
``claim_approval`` directly (the endpoint lands at 5.4/5.5).

Gate purity is tested through the graph, not by calling the node body:
``interrupt()`` outside a compiled run raises (probed), and langgraph
RE-EXECUTES an interrupted node from the top on resume — a plain re-invoke
on a paused thread reproduces the footgun exactly (probe-verified).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiosqlite
from langgraph.types import Command
from mcp.client.client import Client

from aiops_sentinel.graph.state import ApprovalInterruptPayload
from aiops_sentinel.graph.workflow import DURABILITY, compile_graph, make_saver
from aiops_sentinel.store.approvals import claim_approval, get_approval
from aiops_sentinel.tools.mcp_adapter import build_mcp_server
from aiops_sentinel.tools.registry import ToolDeps

from conftest import DEFAULT_THREAD
from test_graph import CHUNK_BODY, StubLLM, arm_execute_routes, make_incident, rca_output, seed_chunk


@asynccontextmanager
async def open_graph(db, settings, http, llm, *, chunks=None) -> AsyncIterator[tuple]:
    """(graph, cfg) with the saver connection's context owned HERE — exiting
    it IS the lifecycle (there is no close(); D4). The restart test exits
    one and opens another over the same file."""
    from conftest import StubRetriever

    retriever = StubRetriever(chunks=chunks or [])
    deps = ToolDeps(db=db, settings=settings, http=http, retriever=retriever)
    server = build_mcp_server(lambda: deps)
    async with Client(server, raise_exceptions=True) as client:
        async with aiosqlite.connect(str(settings.STATE_DB_PATH)) as saver_conn:
            saver = make_saver(saver_conn)
            await saver.setup()
            graph = compile_graph(
                db, llm, retriever, client, saver, http=http, settings=settings
            )
            yield graph, {"configurable": {"thread_id": DEFAULT_THREAD}}


def approval_state() -> dict:
    """An incident whose RCA lands in APPROVAL_REQUIRED: reset_pool is
    high risk (D8 row 2) regardless of confidence/citations."""
    return {
        "thread_id": DEFAULT_THREAD,
        "incident": make_incident(
            error_signature="PoolExhaustion", error_type="PoolTimeout"
        ).model_dump(mode="json"),
    }


def approval_llm(cid: str | None = None) -> StubLLM:
    citations = []
    if cid:
        from aiops_sentinel.graph.state import LLMCitation

        citations = [LLMCitation(ref=cid, quote="cache exhausted")]
    return StubLLM(output=rca_output("reset_pool", 0.9, citations=citations))


async def _pause(db, settings, http, llm, *, state=None, **kwargs):
    """Invoke to the interrupt; returns (graph, cfg, out, snapshot).
    ``state`` replaces the default input (approval_state) — e.g. an aged
    ``received_at`` for honest-timing tests."""
    graph_ctx = open_graph(db, settings, http, llm, **kwargs)
    graph, cfg = await graph_ctx.__aenter__()
    out = await graph.ainvoke(
        state if state is not None else approval_state(),
        config=cfg,
        durability=DURABILITY,
    )
    assert "__interrupt__" in out, "expected the gate to pause"
    snap = await graph.aget_state(cfg)
    return graph_ctx, graph, cfg, out, snap


def interrupt_payload(snap) -> dict:
    assert len(snap.tasks) == 1 and snap.tasks[0].interrupts
    return snap.tasks[0].interrupts[0].value


async def _counts(db) -> tuple[int, int, int]:
    async with db.execute("SELECT COUNT(*) FROM approval_requests") as cur:
        approvals = (await cur.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM operations") as cur:
        operations = (await cur.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM execution_attempts") as cur:
        attempts = (await cur.fetchone())[0]
    return approvals, operations, attempts


async def _op_status(db) -> str:
    async with db.execute(
        "SELECT status FROM operations WHERE thread_id = ?", (DEFAULT_THREAD,)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else "?"


# ---------------------------------------------------------------------------
# The interrupt payload
# ---------------------------------------------------------------------------


async def test_interrupt_payload_is_wellformed(db, settings, http, remote) -> None:
    """The APPROVAL_REQUIRED pause carries a complete, validated payload:
    every ApprovalInterruptPayload field, the operation pointer, the frozen
    dry-run, and the row's expiry (not a recomputed one)."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, snap = await _pause(db, settings, http, approval_llm(cid))
    try:
        payload = interrupt_payload(snap)
        validated = ApprovalInterruptPayload.model_validate(payload)  # round-trips
        assert validated.thread_id == DEFAULT_THREAD
        assert validated.operation_id
        assert validated.action == "reset_pool"
        assert validated.target == "person-api"
        assert validated.risk_class == "high"
        assert validated.confidence == 0.9
        assert validated.expires_at  # datetime, read FROM the row
        assert validated.dry_run["preview"]["reset_count_before"] == 7
        assert validated.rca_summary
        # PENDING row + operation exist; nothing decided yet.
        assert await _counts(db) == (1, 1, 0)
        assert await _op_status(db) == "PENDING"
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# The claim protocol (D9) — the row decides, never the resume value
# ---------------------------------------------------------------------------


async def test_resume_claimed_approved_executes(db, settings, http, remote) -> None:
    """Claim APPROVED (the endpoint's job, here via the store function) ->
    resume -> the handler runs under mode='approval' -> attempt mode
    'approved', operation SUCCEEDED."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        claimed = await claim_approval(
            db, DEFAULT_THREAD, to_status="APPROVED", approved_by="operator@test"
        )
        assert claimed
        out = await graph.ainvoke(
            Command(resume={"approved": True, "approved_by": "operator@test"}),
            config=cfg,
            durability=DURABILITY,
        )
        assert out["execution"]["status"] == "SUCCEEDED"
        assert out["execution"]["mode"] == "approved"  # approval -> approved
        assert out["approval"]["approved"] is True
        assert await _op_status(db) == "SUCCEEDED"
        approvals, operations, attempts = await _counts(db)
        assert (approvals, operations, attempts) == (1, 1, 1)
        async with db.execute(
            "SELECT mode, status FROM execution_attempts"
        ) as cur:
            assert tuple(await cur.fetchone()) == ("approved", "SUCCEEDED")
    finally:
        await ctx.__aexit__(None, None, None)


async def test_resume_claimed_rejected_terminates(db, settings, http, remote) -> None:
    """Claim REJECTED -> resume with approved=False -> operation REJECTED,
    NO execution row, graph completes through finalize."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        claimed = await claim_approval(
            db, DEFAULT_THREAD, to_status="REJECTED", approved_by="operator@test"
        )
        assert claimed
        out = await graph.ainvoke(
            Command(resume={"approved": False, "approved_by": "operator@test"}),
            config=cfg,
            durability=DURABILITY,
        )
        assert out.get("execution") is None
        assert out["approval"]["approved"] is False
        assert await _op_status(db) == "REJECTED"
        approvals, operations, attempts = await _counts(db)
        assert (approvals, operations, attempts) == (1, 1, 0)
        assert not any("remediation" in p for p in remote.paths_called())
    finally:
        await ctx.__aexit__(None, None, None)


async def test_resume_without_claim_is_defensively_expired(db, settings, http, remote) -> None:
    """Stale/forged Command: resume arrives but NO claim landed (the row is
    still PENDING). The gate verifies the claim, never writes it (D9):
    defensive EXPIRED transition, approval None, finalize — and the handler
    is NEVER invoked (no remediation call on the wire)."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        out = await graph.ainvoke(
            Command(resume={"approved": True, "approved_by": "forged"}),
            config=cfg,
            durability=DURABILITY,
        )
        assert out.get("execution") is None
        assert out.get("approval") is None  # the row decided: nothing claimed
        assert await _op_status(db) == "EXPIRED"
        # The approval row is untouched by the gate — the endpoint owns it.
        async with db.execute(
            "SELECT status FROM approval_requests WHERE thread_id = ?",
            (DEFAULT_THREAD,),
        ) as cur:
            assert (await cur.fetchone())[0] == "PENDING"
        approvals, operations, attempts = await _counts(db)
        assert (approvals, operations, attempts) == (1, 1, 0)
        assert not any("remediation" in p for p in remote.paths_called())
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# v3 D3 — the ingest replay guard: one push per thread, ever
# ---------------------------------------------------------------------------


def _ingest_posts(remote) -> list:
    return [
        r for r in remote.requests
        if r.method == "POST" and r.url.path == "/api/v1/incidents"
    ]


async def test_resume_fires_no_second_ingest_post(db, settings, http, remote) -> None:
    """The guard's headline proof: the ingest push fires ONCE, on initial
    gate entry — the pending-approval incident lands BEFORE the interrupt,
    its id persisted on the row. Resume re-executes the gate from the top
    (LangGraph's documented footgun); the node-entry guard sees the prior
    approval row and skips the push: still exactly ONE ingest POST on the
    wire. The resume-path gate return carries the id read back from the row
    — the EXECUTED status write keys on it."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        # Pre-interrupt: the incident landed with its policy outcome.
        ingests = _ingest_posts(remote)
        assert len(ingests) == 1
        body = json.loads(ingests[0].content)
        assert body["policy_mode"] == "APPROVAL_REQUIRED"
        assert body["policy_reason"]  # the D8 row's reason text
        # The id persisted on the row — an interrupted node's update never
        # lands, so the resume replay reads it back from here.
        row = await get_approval(db, DEFAULT_THREAD)
        assert row["incident_id"] == "42"

        await claim_approval(
            db, DEFAULT_THREAD, to_status="APPROVED", approved_by="operator@test"
        )
        out = await graph.ainvoke(
            Command(resume={"approved": True, "approved_by": "operator@test"}),
            config=cfg,
            durability=DURABILITY,
        )
        assert out["execution"]["status"] == "SUCCEEDED"
        assert out["incident_id"] == "42"  # the resume-path gate return

        # The replay fired NO second POST — the guard held.
        assert len(_ingest_posts(remote)) == 1
        # The EXECUTED status write keyed on the read-back id, once.
        assert remote.paths_called().count("POST /api/v1/incidents/42/status") == 1
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# Gate purity — the documented footgun's regression guard
# ---------------------------------------------------------------------------


async def test_gate_purity_double_invoke(db, settings, http, remote) -> None:
    """Langgraph re-executes an interrupted node from the top; a re-invoke
    on the paused thread reproduces exactly that (probe-verified). The
    gate's pre-interrupt behavior is insert-if-absent + read, so the second
    execution changes NO row counts and produces a BYTE-IDENTICAL payload —
    if a future change adds a side effect before interrupt(), this fails."""
    arm_execute_routes(remote, action="reset_pool")
    ctx, graph, cfg, _out, snap1 = await _pause(db, settings, http, approval_llm())
    try:
        payload1 = interrupt_payload(snap1)
        before = await _counts(db)
        assert before == (1, 1, 0)

        # Re-invoke on the paused thread: the gate re-executes from the top
        # and pauses again (no resume value supplied).
        out2 = await graph.ainvoke(None, config=cfg, durability=DURABILITY)
        assert "__interrupt__" in out2
        snap2 = await graph.aget_state(cfg)
        payload2 = interrupt_payload(snap2)

        assert await _counts(db) == before  # no duplicate rows, ever
        assert payload1 == payload2  # byte-identical (expiry read from the row)
        # v3 D3: the replay fired NO second ingest POST — the node-entry
        # guard saw the prior approval row and skipped the push.
        assert len(_ingest_posts(remote)) == 1

        # Now the real resume: still exactly one of everything.
        await claim_approval(
            db, DEFAULT_THREAD, to_status="APPROVED", approved_by="operator@test"
        )
        out3 = await graph.ainvoke(
            Command(resume={"approved": True, "approved_by": "operator@test"}),
            config=cfg,
            durability=DURABILITY,
        )
        assert out3["execution"]["status"] == "SUCCEEDED"
        assert await _counts(db) == (1, 1, 1)  # no duplicate execution rows
    finally:
        await ctx.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# Restart-resume — the headline durability proof
# ---------------------------------------------------------------------------


async def test_restart_resume_executes_after_saver_rebuild(db, settings, http, remote) -> None:
    """The test that justifies SQLite-over-InMemorySaver: pause, EXIT the
    saver connection's context (the lifecycle — no close()), open a NEW
    graph over the SAME file, claim, resume -> the execution record exists
    with mode='approved'. The process 'restarted'; the decision survived."""
    arm_execute_routes(remote, action="reset_pool")

    # (1) Pause in the FIRST graph instance, then tear it all down.
    ctx1, graph1, cfg, _out, _snap = await _pause(db, settings, http, approval_llm())
    try:
        assert await _counts(db) == (1, 1, 0)
    finally:
        await ctx1.__aexit__(None, None, None)  # conn context exit IS shutdown

    # (2) "Restart": a fresh saver over the same file, a fresh graph —
    # opened WITHOUT invoking; the thread is already paused on disk.
    ctx2 = open_graph(db, settings, http, approval_llm())
    graph2, cfg2 = await ctx2.__aenter__()

    # (3) Claim + resume on the NEW instance.
    claimed = await claim_approval(
        db, DEFAULT_THREAD, to_status="APPROVED", approved_by="operator@test"
    )
    assert claimed
    out = await graph2.ainvoke(
        Command(resume={"approved": True, "approved_by": "operator@test"}),
        config=cfg2,
        durability=DURABILITY,
    )
    assert out["execution"]["status"] == "SUCCEEDED"
    assert out["execution"]["mode"] == "approved"
    assert await _op_status(db) == "SUCCEEDED"
    assert await _counts(db) == (1, 1, 1)
    await ctx2.__aexit__(None, None, None)