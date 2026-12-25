"""Task 4.2 — the MCP surface (D6): in-process client + HTTP mount.

Everything the graph's in-process client and an external MCP host would do,
against the REAL registry-generated server: real schema validation, real
``is_error`` semantics, structured content that ``model_validate``s cleanly.
Doubles are the conftest's constructor injections (D12) — nothing patches
internals; the HTTP tests run a REAL uvicorn on an ephemeral loopback port.

The in-process client is opened INSIDE each test (``connected``), never as
an async fixture: mcp 2.3.0's client owns an anyio task group, and anyio
refuses to exit a cancel scope in a different task than it was entered in —
a fixture's setup task != teardown task crashes at teardown (12 errors the
first run proved). Per-test sessions mirror the graph's own usage anyway.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel

from aiops_sentinel.tools.mcp_adapter import build_mcp_server
from aiops_sentinel.tools.models import (
    DryRunPayload,
    ExecuteToolResult,
    RecentIncidents,
    RetrievedChunk,
    RetrievedChunkPage,
    TelemetrySnapshot,
    TraceContext,
)
from aiops_sentinel.tools.registry import build_registry

from conftest import arm_evidence, ow_incident, ow_payload, person_api_cache, person_api_pool


# ---------------------------------------------------------------------------
# The server under test + its two transports (D6's two consumers)
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_server(deps) -> MCPServer:
    """The registry-generated server, deps injected per call (D12)."""
    return build_mcp_server(lambda: deps)


@asynccontextmanager
async def connected(mcp_server: MCPServer) -> AsyncIterator[Client]:
    """Consumer 1 — the graph's invocation path (D6): the in-process client
    with the design's raise_exceptions=True. Opened per test, see module
    docstring for why not a fixture."""
    async with Client(mcp_server, raise_exceptions=True) as c:
        yield c


def _mounted_app(mcp_server: MCPServer) -> FastAPI:
    """api.py's D6 mount pattern, verbatim: the session manager's run() in
    the lifespan (Mount disables sub-app lifespan), Mount at "/" — never
    "/mcp", which double-prefixes and 404s — so the endpoint lands at /mcp
    via the SDK's default streamable_http_path on the inner app."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/", mcp_server.streamable_http_app())
    return app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest_asyncio.fixture
async def http_port(mcp_server):
    """Consumer 2's real transport: uvicorn on an ephemeral loopback port;
    yields the port. The server-side deps come from the same fixture chain
    as the in-process tests (FakeRemote/MockTransport, StubRetriever)."""
    config = uvicorn.Config(
        _mounted_app(mcp_server), host="127.0.0.1", port=_free_port(), log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn never started"
        await asyncio.sleep(0.01)
    yield config.port
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive(), "uvicorn did not shut down"


# ---------------------------------------------------------------------------
# +v: the registry IS the tool list (single source — D6)
# ---------------------------------------------------------------------------


async def test_list_tools_matches_the_registry_exactly(mcp_server):
    async with connected(mcp_server) as client:
        listed = (await client.list_tools()).tools
    registry = build_registry()
    assert [t.name for t in listed] == list(registry)
    for tool in listed:
        assert tool.description == registry[tool.name].description
        # The annotation IS the output schema (design Interfaces): every
        # registry entry annotates a Pydantic model, never a bare dict —
        # the bare-dict trap below is why.
        assert tool.output_schema is not None


# ---------------------------------------------------------------------------
# +v: all six tools through the in-process client (real schema validation,
# real is_error semantics, structured content the node model_validate()s)
# ---------------------------------------------------------------------------


async def test_get_trace_context_over_mcp(mcp_server, remote):
    remote.route("GET", "/dashboard/data/", ow_payload([ow_incident()]))
    # v9: the log rides from the evidence endpoint, not the poll payload.
    arm_evidence(remote, {1: "2026-12-05 pool timeout on trace-abc123"})
    async with connected(mcp_server) as client:
        result = await client.call_tool("get_trace_context", {"trace_id": "trace-abc123"})
    assert result.is_error is False
    out = TraceContext.model_validate(result.structured_content)
    assert out.trace_id == "trace-abc123"
    assert len(out.related_incidents) == 1
    assert out.related_incidents[0].service == "person-api"
    assert "span retrieval deferred" in out.note  # D13's note, contract-verbatim


async def test_get_service_telemetry_over_mcp(mcp_server, remote):
    remote.route("GET", "/api/v1/telemetry/pool", person_api_pool(reset_count=2))
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=5))
    remote.route("GET", "/dashboard/data/", ow_payload([ow_incident()]))
    async with connected(mcp_server) as client:
        result = await client.call_tool("get_service_telemetry", {"service": "person-api"})
    assert result.is_error is False
    out = TelemetrySnapshot.model_validate(result.structured_content)
    assert out.pool["reset_count"] == 2
    assert out.cache["flush_count"] == 5
    assert out.recent_5xx == 1  # seeded incident created now (proxy window)


async def test_query_runbook_over_mcp(mcp_server, retriever):
    retriever.chunks = [
        RetrievedChunk(
            chunk_id="c" * 16,
            doc_id="pool_exhaustion",
            section="Remediation",
            body_excerpt="reset the pool",
            score=0.8,
            source_kind="runbook",
        )
    ]
    async with connected(mcp_server) as client:
        result = await client.call_tool("query_runbook", {"query": "pool exhaustion", "k": 3})
    assert result.is_error is False
    out = RetrievedChunkPage.model_validate(result.structured_content)
    assert [c.chunk_id for c in out.chunks] == ["c" * 16]
    assert retriever.calls == [("pool exhaustion", 3)]  # args crossed the wire faithfully


async def test_list_recent_incidents_over_mcp_default_window(mcp_server, remote, ts):
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, created_at=ts(-60)),
                ow_incident(incident_id=2, created_at=ts(-7200)),  # outside the window
            ]
        ),
    )
    # No arguments: the synthesized signature's default (window_seconds=3600)
    # must survive synthesis — the model default fills it either way.
    async with connected(mcp_server) as client:
        result = await client.call_tool("list_recent_incidents", {})
    assert result.is_error is False
    out = RecentIncidents.model_validate(result.structured_content)
    assert len(out.incidents) == 1
    assert len(out.incidents[0].fp) == 16  # tool-derived fp (salted — 4.1 note)


async def test_build_dry_run_over_mcp(mcp_server, remote):
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=7))
    async with connected(mcp_server) as client:
        result = await client.call_tool(
            "build_dry_run", {"action": "flush_cache", "target": "person-api"}
        )
    assert result.is_error is False
    out = DryRunPayload.model_validate(result.structured_content)
    assert out.preview["flush_count_before"] == 7  # frozen reconcile baseline
    assert out.reversible is False
    assert out.approval_id is None  # the preview precedes any approval row


async def test_execute_remediation_over_mcp(mcp_server, remote, seed_approval, seed_operation):
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    remote.route(
        "POST",
        "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(
            200,
            json={
                "action": "flush_cache",
                "applied_at": "2026-12-05T00:00:00.000Z",
                "flush_count": 8,
            },
        ),
    )
    async with connected(mcp_server) as client:
        result = await client.call_tool(
            "execute_remediation",
            {"action": "flush_cache", "target": "person-api", "approval_id": thread},
        )
    assert result.is_error is False
    out = ExecuteToolResult.model_validate(result.structured_content)
    assert out.status == "EXECUTED"
    assert out.operation_id == op_id
    assert out.operation_status == "SUCCEEDED"
    # The node validates attempt into ExecutionRecord (5.x) and never
    # re-reads the store — the dict must carry the record's fields.
    assert out.attempt["operation_id"] == op_id
    assert out.attempt["attempt_no"] == 1
    assert out.attempt["mode"] == "approved"  # approval_requests.mode -> attempt mode


# ---------------------------------------------------------------------------
# -v: schema validation + the ToolError regression guard
# ---------------------------------------------------------------------------


async def test_missing_required_argument_is_an_error_result(mcp_server):
    async with connected(mcp_server) as client:
        result = await client.call_tool("get_trace_context", {})
    assert result.is_error is True
    assert result.structured_content is None
    assert "trace_id" in result.content[0].text  # the rejection names the field


async def test_non_whitelisted_action_rejected_at_the_wire_schema(mcp_server):
    # Literal["flush_cache", "reset_pool"] rides the synthesized signature
    # into a wire-level enum schema — the SDK rejects before the handler.
    async with connected(mcp_server) as client:
        result = await client.call_tool(
            "build_dry_run", {"action": "drop_db", "target": "person-api"}
        )
    assert result.is_error is True
    assert result.structured_content is None


async def test_model_constraint_violation_is_a_readable_error(mcp_server):
    # k=0 passes the type-level wire schema (integer) but fails the model's
    # ge=1 — the wrapper bridges ValidationError into a readable is_error:
    # never a crash, never a raise through the graph.
    async with connected(mcp_server) as client:
        result = await client.call_tool("query_runbook", {"query": "pool", "k": 0})
    assert result.is_error is True
    assert result.structured_content is None
    assert "query_runbook" in result.content[0].text


async def test_toolerror_mid_execute_is_error_with_no_structured_content(
    mcp_server, seed_approval, seed_operation, db
):
    """THE regression guard (design Interfaces): a ToolError mid-execute
    yields is_error=True with structured_content=None; the node routes to a
    lifecycle outcome and NEVER validates structured_content off an error.
    The live-EXECUTING conflict is the design's named idempotency path."""
    thread = await seed_approval()
    op_id = await seed_operation(thread)
    await db.execute(
        "UPDATE operations SET status = 'EXECUTING' WHERE operation_id = ?", (op_id,)
    )
    await db.commit()

    async with connected(mcp_server) as client:
        result = await client.call_tool(
            "execute_remediation",
            {"action": "flush_cache", "target": "person-api", "approval_id": thread},
        )
    assert result.is_error is True
    assert result.structured_content is None
    assert "EXECUTING" in result.content[0].text

    # The node's consumption pattern, verbatim (5.x owns this shape):
    if result.is_error:
        outcome = "LIFECYCLE_ROUTE"  # never touches structured_content here
    else:
        outcome = ExecuteToolResult.model_validate(result.structured_content).status
    assert outcome == "LIFECYCLE_ROUTE"


async def test_unknown_approval_is_a_server_side_refusal(mcp_server):
    async with connected(mcp_server) as client:
        result = await client.call_tool(
            "execute_remediation",
            {"action": "flush_cache", "target": "person-api", "approval_id": "incident-nope"},
        )
    assert result.is_error is True
    assert result.structured_content is None
    assert "not found" in result.content[0].text


async def test_unexpected_handler_exception_never_reaches_the_caller_as_crash_detail():
    """-v: a handler bug (anything but ToolError) stays a server-log crash —
    the client gets a generic is_error result; the crash detail never
    crosses the protocol, and nothing raises through the graph (probe:
    mcp 2.3.0 wraps it as UnexpectedToolError -> generic is_error)."""

    async def crashing(x: int) -> BaseModel:
        raise RuntimeError("secret crash detail XYZ")

    server = MCPServer("crash-probe")
    server.add_tool(crashing, name="crashy", description="crashes")
    async with Client(server, raise_exceptions=True) as c:
        result = await c.call_tool("crashy", {"x": 1})
    assert result.is_error is True
    assert result.structured_content is None
    assert "secret crash detail" not in result.content[0].text


# ---------------------------------------------------------------------------
# Startup-order guard (mcp 2.3.0's lazy session_manager)
# ---------------------------------------------------------------------------


def test_session_manager_raises_before_streamable_http_app():
    server = MCPServer("guard-probe")
    with pytest.raises(RuntimeError, match="streamable_http_app"):
        _ = server.session_manager
    # api.py's construction order keeps this safe: streamable_http_app()
    # runs at import, before any lifespan touches session_manager.
    app = server.streamable_http_app()
    assert app is not None
    assert server.session_manager is not None


# ---------------------------------------------------------------------------
# -v: the bare-dict trap (why every return annotation is a Pydantic model)
# ---------------------------------------------------------------------------


async def test_bare_dict_annotation_yields_no_structured_content_even_on_success():
    async def dicty() -> dict:  # the trap: success, but no structured content
        return {"total": 1}

    server = MCPServer("dict-probe")
    server.add_tool(dicty, name="dicty", description="bare-dict probe")
    async with Client(server) as c:
        result = await c.call_tool("dicty", {})
    assert result.is_error is False
    assert result.structured_content is None


# ---------------------------------------------------------------------------
# +v/-v: the HTTP mount (real uvicorn, ephemeral loopback port)
# ---------------------------------------------------------------------------


async def test_read_tool_over_http_mount(http_port, remote):
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload([ow_incident(incident_id=9, status="EXECUTED")]),
    )
    async with Client(f"http://127.0.0.1:{http_port}/mcp") as c:
        listed = (await c.list_tools()).tools
        assert {t.name for t in listed} == set(build_registry())
        result = await c.call_tool("list_recent_incidents", {"window_seconds": 3600})
    assert result.is_error is False
    out = RecentIncidents.model_validate(result.structured_content)
    assert len(out.incidents) == 1
    assert out.incidents[0].status == "EXECUTED"


async def test_foreign_host_header_gets_421(http_port):
    # D6/M1: streamable_http_app() is localhost-only by default — DNS
    # rebinding protection answers a foreign Host with 421 before any MCP
    # processing. No transport_security allowlist is configured in v2.
    async with httpx.AsyncClient() as h:
        resp = await h.post(
            f"http://127.0.0.1:{http_port}/mcp",
            headers={"Host": "evil.example.com", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    assert resp.status_code == 421
