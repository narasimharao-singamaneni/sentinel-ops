"""Task 5.3 — graph routing + state (design Testing Philosophy).

Every test builds its own graph with a fresh ``AsyncSqliteSaver`` on the
tmp-file store (the documented LangGraph pattern — no state leaks between
tests) and a stub ``StructuredLLM`` injected through ``compile_graph``
(constructor argument, never mock.patch). Routing assertions come from the
terminal state shape, not from log scraping. Tools run over the REAL
in-process MCP client — real schema validation, real ``is_error``
semantics.
"""

from __future__ import annotations

import json
from typing import Any

import aiosqlite
import httpx
import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from mcp.client.client import Client

from aiops_sentinel.graph.state import (
    Citation,
    IncidentEvent,
    LLMCitation,
    LLMRCAOutput,
)
from aiops_sentinel.graph.workflow import DURABILITY, compile_graph, make_saver
from aiops_sentinel.llm.client import LLMUnavailable
from aiops_sentinel.rag.index import chunk_id_for
from aiops_sentinel.store.approvals import get_approval
from aiops_sentinel.tools.mcp_adapter import build_mcp_server
from aiops_sentinel.tools.models import RetrievedChunk
from aiops_sentinel.tools.registry import ToolDeps

from conftest import DEFAULT_THREAD, FakeRemote, StubRetriever, ow_payload, person_api_cache, person_api_pool

# ---------------------------------------------------------------------------
# Shared fixtures/helpers
# ---------------------------------------------------------------------------

CHUNK_BODY = "person-api cache exhausted — flush the in-process cache to recover"
CHUNK_DOC = "runbooks/cache_staleness"


class StubLLM:
    """StructuredLLM protocol double — returns a canned LLMRCAOutput or
    raises the configured exception (D12: constructor injection)."""

    def __init__(self, output: LLMRCAOutput | None = None, raises: Exception | None = None):
        self.output = output
        self.raises = raises
        self.calls: list[tuple[Any, list, float]] = []

    async def complete_structured(self, schema, messages, temperature: float = 0.0):
        self.calls.append((schema, messages, temperature))
        if self.raises is not None:
            raise self.raises
        return self.output


def make_incident(**overrides: Any) -> IncidentEvent:
    fields: dict[str, Any] = {
        "service": "person-api",
        "endpoint": "/api/v1/items",
        "error_signature": "CacheMissStorm",
        "error_type": "CacheExhaustion",
        "timestamp": "2026-12-06T12:00:00.000Z",
        "trace_id": "trace-abc",
        "request_id": "req-xyz",
        "raw_log": "cache exhaustion detected",
        "fingerprint": "f" * 16,
    }
    fields.update(overrides)
    return IncidentEvent(**fields)


async def seed_chunk(db: aiosqlite.Connection, meta: dict | None = None) -> str:
    """One real rag_chunks row — the citation validator reads the FULL body,
    so a test citation's quote must be a substring of it."""
    cid = chunk_id_for(CHUNK_DOC, "remediation", CHUNK_BODY)
    await db.execute(
        "INSERT INTO rag_chunks (chunk_id, doc_id, section, body, meta_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (cid, CHUNK_DOC, "remediation", CHUNK_BODY, json.dumps(meta or {})),
    )
    await db.commit()
    return cid


def arm_execute_routes(
    remote: FakeRemote, *, action: str = "flush_cache", incident_id: int = 42,
    with_history: bool = True,
) -> None:
    """The routes the AUTO/APPROVAL happy paths hit, in invocation order:
    history read, telemetry baseline, the mutation, ingest, ROI write-back,
    the incident-STATUS write (Task 5.5 armed it — the graph's execute node
    is the sole incident-status writer, posting {"status": "EXECUTED"} to
    openwindow's guarded route)."""
    if with_history:
        remote.route("GET", "/dashboard/data/", lambda req: ow_payload([]))
    if action == "flush_cache":
        remote.route("GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=3))
    else:
        remote.route("GET", "/api/v1/telemetry/pool", lambda req: person_api_pool(reset_count=7))
    remote.route(
        "POST", f"/api/v1/remediation/{action}",
        lambda req: httpx.Response(200, json={"applied": True, "applied_at": "2026-12-06T12:00:01.000Z"}),
    )
    remote.route(
        "POST", "/api/v1/incidents",
        lambda req: httpx.Response(201, json={"id": incident_id, "status": "NEW"}),
    )
    remote.route(
        "POST", f"/api/v1/incidents/{incident_id}/roi",
        lambda req: httpx.Response(200, json={"id": incident_id, "roi": {}}),
    )
    remote.route(
        "POST", f"/api/v1/incidents/{incident_id}/status",
        lambda req: httpx.Response(200, json={"id": incident_id, "status": "EXECUTED"}),
    )


async def run_graph(
    db, settings, http, llm, *, chunks=None, thread_id=DEFAULT_THREAD,
    incident=None,
) -> dict:
    """Build + compile + invoke the graph once; returns the terminal state.
    The in-process Client is opened INSIDE the test's async context (never
    an async fixture — anyio cancel-scope teardown crash, test_tools_mcp's
    module docstring)."""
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
            state = {
                "thread_id": thread_id,
                "incident": (incident or make_incident()).model_dump(mode="json"),
            }
            cfg = {"configurable": {"thread_id": thread_id}}
            return await graph.ainvoke(state, config=cfg, durability=DURABILITY)


def rca_output(action: str = "flush_cache", confidence: float = 0.9, citations=None) -> LLMRCAOutput:
    return LLMRCAOutput(
        root_cause="cache exhaustion",
        confidence=confidence,
        evidence_citations=citations or [],
        dry_run_action=action,  # type: ignore[arg-type]
        reasoning="cache counters show exhaustion",
    )


# ---------------------------------------------------------------------------
# Routing — the three policy branches
# ---------------------------------------------------------------------------


async def test_auto_branch_executes_inline(db, settings, http, remote) -> None:
    """AUTO: whitelisted low-risk + confidence >= threshold + >= 1 verified
    runbook citation -> inline execution, no interrupt, SUCCEEDED record."""
    cid = await seed_chunk(db, meta={"manual_triage_base_minutes": 120})
    arm_execute_routes(remote, action="flush_cache")
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9,
            citations=[LLMCitation(ref=cid, quote="cache exhausted")],
        )
    )
    out = await run_graph(db, settings, http, llm)

    assert out["policy"]["mode"] == "AUTO"
    assert out["execution"]["status"] == "SUCCEEDED"
    assert out["execution"]["mode"] == "auto"  # approval row mode="auto"
    assert out["operation_id"]
    # The incident-status write went through openwindow's guarded route
    # (armed at Task 5.5) with the node's only legal body — the graph is
    # the SOLE incident-status writer (D9 across services).
    assert "POST /api/v1/incidents/42/status" in remote.paths_called()
    status_req = next(
        r for r in remote.requests if r.url.path == "/api/v1/incidents/42/status"
    )
    assert json.loads(status_req.content) == {"status": "EXECUTED"}
    # The mutation itself went through the whitelisted person-api endpoint.
    assert "POST /api/v1/remediation/flush_cache" in remote.paths_called()
    assert out["roi"]["writeback_status"] == "ok"
    assert out["roi"]["manual_base_minutes"] == 120  # top-citation frontmatter
    assert out["degraded"] is False


async def test_manual_review_terminates_without_rows(db, settings, http, remote) -> None:
    """MANUAL_REVIEW: no operation, no approval, no execution — the graph
    still finalizes (ROI is computed and written back)."""
    arm_execute_routes(remote)  # only ingest/roi/history are used
    llm = StubLLM(output=rca_output("manual_review", 0.9))
    out = await run_graph(db, settings, http, llm)

    assert out["policy"]["mode"] == "MANUAL_REVIEW"
    assert out.get("operation_id") is None
    assert out.get("execution") is None
    assert out["roi"] is not None
    async with db.execute("SELECT COUNT(*) FROM operations") as cur:
        assert (await cur.fetchone())[0] == 0
    async with db.execute("SELECT COUNT(*) FROM approval_requests") as cur:
        assert (await cur.fetchone())[0] == 0
    # manual_review never reaches the telemetry/mutation surface.
    assert "GET /api/v1/telemetry/cache" not in remote.paths_called()
    assert not any("remediation" in p for p in remote.paths_called())


async def test_approval_branch_interrupts(db, settings, http, remote) -> None:
    """APPROVAL_REQUIRED (reset_pool = high risk): the graph pauses at the
    gate with a PENDING approval + operation row (the resume mechanics are
    test_hitl's)."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote, action="reset_pool")
    llm = StubLLM(
        output=rca_output("reset_pool", 0.9, citations=[LLMCitation(ref=cid, quote="cache exhausted")])
    )
    out = await run_graph(db, settings, http, llm)

    assert "__interrupt__" in out  # paused, not completed
    async with db.execute(
        "SELECT status, mode FROM approval_requests WHERE thread_id = ?", (DEFAULT_THREAD,)
    ) as cur:
        row = await cur.fetchone()
    assert tuple(row) == ("PENDING", "approval")
    async with db.execute(
        "SELECT status FROM operations WHERE thread_id = ?", (DEFAULT_THREAD,)
    ) as cur:
        assert (await cur.fetchone())[0] == "PENDING"


async def test_ingest_push_fires_for_all_three_policy_outcomes(
    db, settings, http, remote
) -> None:
    """v3 D3: the best-effort ingest moved from diagnose to the gate — it
    fires for ALL THREE policy outcomes (every incident lands with its
    outcome), the payload carries policy_mode + policy_reason, and on the
    APPROVAL path the push lands BEFORE the interrupt (the row carries the
    id — an interrupted node's state update never lands)."""
    cid = await seed_chunk(db)
    # Both actions' routes: flush_cache (the AUTO phase executes it) and
    # the pool telemetry (the APPROVAL phase's build_dry_run reads it —
    # reset_pool's remediation route is NOT armed: the paused thread never
    # executes here; resuming is test_hitl's).
    arm_execute_routes(remote, action="flush_cache")
    remote.route(
        "GET", "/api/v1/telemetry/pool", lambda req: person_api_pool(reset_count=7)
    )

    # MANUAL_REVIEW — row 1: the action is not in the whitelist.
    out_mr = await run_graph(
        db, settings, http,
        StubLLM(output=rca_output("manual_review", 0.9)),
        thread_id="incident-" + "a" * 16 + "-" + "aaaa1111",
    )
    assert out_mr["policy"]["mode"] == "MANUAL_REVIEW"
    assert out_mr["incident_id"] == "42"  # the gate's return carries it

    # AUTO — whitelisted low-risk + confidence floor + verified citation.
    out_auto = await run_graph(
        db, settings, http,
        StubLLM(
            output=rca_output(
                "flush_cache", 0.9,
                citations=[LLMCitation(ref=cid, quote="cache exhausted")],
            )
        ),
        thread_id="incident-" + "b" * 16 + "-" + "bbbb2222",
    )
    assert out_auto["policy"]["mode"] == "AUTO"
    assert out_auto["incident_id"] == "42"

    # APPROVAL_REQUIRED — reset_pool is high risk; the graph pauses.
    out_appr = await run_graph(
        db, settings, http,
        StubLLM(
            output=rca_output(
                "reset_pool", 0.9,
                citations=[LLMCitation(ref=cid, quote="cache exhausted")],
            )
        ),
        thread_id="incident-" + "c" * 16 + "-" + "cccc3333",
    )
    assert "__interrupt__" in out_appr
    # The push landed BEFORE the interrupt: the row carries the id.
    row = await get_approval(db, "incident-" + "c" * 16 + "-" + "cccc3333")
    assert row["incident_id"] == "42"

    # The wire: exactly one ingest per outcome, each carrying the policy
    # fields (the decision's reason text — every D8 row produces one).
    ingests = [
        r for r in remote.requests
        if r.method == "POST" and r.url.path == "/api/v1/incidents"
    ]
    assert len(ingests) == 3
    for req in ingests:
        body = json.loads(req.content)
        assert body["policy_mode"] in ("AUTO", "APPROVAL_REQUIRED", "MANUAL_REVIEW")
        assert body["policy_reason"]  # never empty — every row carries reasons
    modes = sorted(json.loads(r.content)["policy_mode"] for r in ingests)
    assert modes == ["APPROVAL_REQUIRED", "AUTO", "MANUAL_REVIEW"]


# ---------------------------------------------------------------------------
# Degraded paths
# ---------------------------------------------------------------------------


async def test_llm_unavailable_falls_back_to_manual_review(db, settings, http, remote) -> None:
    """D7 fallback: LLMUnavailable -> server-constructed fallback RCA
    (root_cause llm_unavailable, confidence 0.0, trace citations), the
    graph completes, degraded=True. Ingest un-armed -> incident_id None ->
    ROI write-back not_attempted (never a 5xx path)."""
    llm = StubLLM(raises=LLMUnavailable("timeout"))
    out = await run_graph(db, settings, http, llm)

    assert out["rca"]["root_cause"] == "llm_unavailable"
    assert out["rca"]["confidence"] == 0.0
    assert out["rca"]["fallback"] is True
    assert out["rca"]["fallback_reason"] == "timeout"
    assert out["rca"]["dry_run_action"] == "manual_review"
    kinds = {c["kind"] for c in out["rca"]["evidence_citations"]}
    assert kinds == {"trace", "log"}  # server-side trace refs, never invented
    assert out["degraded"] is True
    assert out["policy"]["mode"] == "MANUAL_REVIEW"
    assert out["roi"]["writeback_status"] == "not_attempted"


async def test_hallucinated_citations_force_manual_review(db, settings, http, remote) -> None:
    """D8 row 4, enforced upstream: the stub's only citations are ghost
    chunk ids -> validator drops them all (confidence halves) ->
    diagnose_rca forces manual_review -> terminal MANUAL_REVIEW. The gate
    never sees the condition (policy.py's docstring)."""
    arm_execute_routes(remote)
    llm = StubLLM(
        output=rca_output(
            "flush_cache", 0.9,
            citations=[LLMCitation(ref="ghost-chunk", quote="cache exhausted")],
        )
    )
    out = await run_graph(db, settings, http, llm)

    assert out["rca"]["dry_run_action"] == "manual_review"  # forced
    assert out["rca"]["confidence"] == 0.45  # one drop, one halving
    assert out["policy"]["mode"] == "MANUAL_REVIEW"
    assert out.get("execution") is None
    assert not any("remediation" in p for p in remote.paths_called())


async def test_history_unavailable_degrades_but_completes(db, settings, http, remote) -> None:
    """Correlation failure is a degrade, never a crash: /dashboard/data/
    un-armed -> ToolError -> is_error -> empty history + degraded=True;
    the counters still count the CURRENT incident."""
    arm_execute_routes(remote, with_history=False)  # history route absent
    llm = StubLLM(output=rca_output("manual_review", 0.9))
    out = await run_graph(db, settings, http, llm)

    assert out["degraded"] is True
    assert out["correlation"]["window_events"] == 1  # the incident itself
    assert out["correlation"]["distinct_error_signatures"] == 1
    assert out["correlation"]["distinct_services"] == 1


# ---------------------------------------------------------------------------
# Prompt assembly + config pins
# ---------------------------------------------------------------------------


async def test_prompt_carries_schema_contract_and_chunks(db, settings, http, remote) -> None:
    """The system prompt states the whitelist + the action-choice guidance
    (follow runbook-corroborated evidence) + the citation rule (never
    invent ids); the user message embeds the incident JSON and the chunks
    as nameable {chunk_id, doc_id, section, body_excerpt} entries;
    temperature is 0; no model name in the prompt (D1)."""
    cid = await seed_chunk(db)
    arm_execute_routes(remote)
    retriever_chunks = [
        RetrievedChunk(
            chunk_id=cid, doc_id=CHUNK_DOC, section="remediation",
            body_excerpt=CHUNK_BODY[:240], score=1.0, source_kind="runbook",
        )
    ]
    llm = StubLLM(output=rca_output("manual_review"))
    await run_graph(db, settings, http, llm, chunks=retriever_chunks)

    _schema, messages, temperature = llm.calls[0]
    assert temperature == 0.0
    system = messages[0]["content"]
    assert "flush_cache" in system and "reset_pool" in system  # whitelist
    assert "corroborate" in system  # action-choice guidance (demo-reliability nudge)
    assert "never invent ids" in system  # citation rule
    assert settings.QWEN_MODEL not in system  # no model name in the prompt
    user = json.loads(messages[1]["content"])
    assert user["incident"]["service"] == "person-api"
    assert user["retrieved_chunks"][0]["chunk_id"] == cid
    assert user["retrieved_chunks"][0]["body_excerpt"]


def test_durability_constant_is_sync() -> None:
    """D4: LangGraph accepts a typo'd durability string silently — the
    module constant + its assertion are the only guard."""
    assert DURABILITY == "sync"


def test_strict_serde_refuses_pydantic_instances_behaviorally() -> None:
    """D4 rule 5, behavioral (no env-var assertion — import-frozen,
    langgraph#7847): the strict serializer DEGRADES a blocked type to its
    raw constructor argument (a dict) + warning — the typed instance does
    NOT survive the round-trip. The lenient saver preserves it. This is why
    every node returns model_dump dicts at the boundary."""
    citation = Citation(kind="trace", ref="trace-1")
    strict = JsonPlusSerializer(allowed_msgpack_modules=None)
    t, blob = strict.dumps_typed(citation)
    back = strict.loads_typed((t, blob))
    assert not isinstance(back, Citation)
    assert back == {"kind": "trace", "ref": "trace-1", "quote": None, "verified": False}

    lenient = JsonPlusSerializer()
    t2, blob2 = lenient.dumps_typed(citation)
    assert isinstance(lenient.loads_typed((t2, blob2)), Citation)