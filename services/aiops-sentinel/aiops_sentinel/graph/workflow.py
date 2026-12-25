"""The compiled graph factory (D3 topology, D4 durability + strict serde).

Topology: ``correlate_and_retrieve -> diagnose_rca -> policy_gate ->
(execute_remediation | finalize)``, with ``policy_gate`` fanning out on
the D8 decision (design's conditional edges, verbatim):

- ``approval is None and policy.mode == "AUTO"`` -> ``execute_remediation``
- ``approval and approval.approved``             -> ``execute_remediation``
- otherwise                                      -> ``finalize``

Two hard pins:

- ``DURABILITY = "sync"`` — passed at EVERY ``ainvoke``/``aupdate_state``
  call site (the API layer, 5.4). "sync" writes the checkpoint BEFORE the
  step returns, so a crash between steps can never lose the decision;
  ``"async"`` would open the D14 crash-window hole. This module exports
  the constant; the call sites import it.
- STRICT serde injected at the saver CONSTRUCTOR:
  ``JsonPlusSerializer(allowed_msgpack_modules=None)`` blocks
  Pydantic-instance channel values (msgpack degrades a blocked type to its
  raw constructor argument + warning — probe-verified; the behavioral test
  in test_graph asserts the typed instance does not survive the
  round-trip). Nodes return ``model_dump(mode="json")`` dicts for exactly
  this reason; langgraph validates channel values against ``GraphState``
  so nodes still receive typed state.
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
import httpx
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph

from ..config import Settings, get_settings
from ..graph.nodes import build_graph_nodes
from ..graph.state import GraphState

log = logging.getLogger("aiops_sentinel.graph.workflow")

# D4 — durability mode for every invoke/resume. Exported for the API layer
# (5.4) to import at each call site; never inline the literal there.
# LangGraph accepts a typo'd durability string SILENTLY (no validation), so
# the constant + this assertion are the only guard (tasks.md 5.3).
DURABILITY = "sync"
assert DURABILITY == "sync", "D4 pins sync durability — see graph/workflow.py"


def _route_after_gate(state: GraphState) -> str:
    """The D8 conditional edge, evaluated on the typed state. ``policy``
    is always present here (policy_gate's every return path sets it); the
    AUTO case carries ``approval is None`` by construction — the gate
    returns no approval dict on AUTO."""
    policy = state.policy
    if policy is None:
        return "finalize"  # unreachable by topology; fail-safe to finalize
    if state.approval is None and policy.mode == "AUTO":
        return "execute_remediation"
    if state.approval is not None and state.approval.approved:
        return "execute_remediation"
    return "finalize"


def build_graph(
    *,
    db: aiosqlite.Connection,
    llm: Any,  # StructuredLLM protocol — Any keeps this import-cheap
    retriever: Any,  # Retriever protocol
    client: Any,  # mcp Client (in-process, opened by the caller)
    settings: Settings,
    http: httpx.AsyncClient,
):
    """Wire the five nodes into a StateGraph. Returns ``(builder,
    nodes)`` — the builder is UNCOMPILED (the checkpointer arrives at
    ``compile_graph``/test compile time); ``nodes`` comes back for
    debugging/direct-node inspection (the suites drive the compiled graph
    — ``interrupt()`` raises outside a run, so node bodies are not
    directly callable in tests)."""
    nodes = build_graph_nodes(
        db=db, llm=llm, retriever=retriever, client=client,
        settings=settings, http=http,
    )
    builder = StateGraph(GraphState)
    builder.add_node("correlate_and_retrieve", nodes["correlate_and_retrieve"])
    builder.add_node("diagnose_rca", nodes["diagnose_rca"])
    builder.add_node("policy_gate", nodes["policy_gate"])
    builder.add_node("execute_remediation", nodes["execute_remediation"])
    builder.add_node("finalize", nodes["finalize"])

    builder.add_edge(START, "correlate_and_retrieve")
    builder.add_edge("correlate_and_retrieve", "diagnose_rca")
    builder.add_edge("diagnose_rca", "policy_gate")
    builder.add_conditional_edges(
        "policy_gate",
        _route_after_gate,
        {"execute_remediation": "execute_remediation", "finalize": "finalize"},
    )
    builder.add_edge("execute_remediation", "finalize")
    builder.add_edge("finalize", END)
    return builder, nodes


def make_saver(conn: aiosqlite.Connection):
    """Strict-msgpack saver construction (D4 rule 5). The SDK's
    ``from_conn_string`` takes no serde argument and never calls
    ``setup()`` — constructing manually is how strict serde gets injected,
    and ``setup()`` is ours to run (langgraph#8549: ``adelete_thread``
    never self-setups, so setup MUST precede any prune). Import kept
    local so importing this module stays cheap for the state-only
    consumers."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    return AsyncSqliteSaver(
        conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None)
    )


def compile_graph(
    db: aiosqlite.Connection,
    llm: Any,
    retriever: Any,
    client: Any,
    saver: Any,
    *,
    http: httpx.AsyncClient | None = None,
    settings: Settings | None = None,
):
    """The production factory (design's ``compile_graph`` seam — the stub
    injection point for tests). ``http``/``settings`` are optional kwargs
    beyond the design's signature (flagged in tasks.md 5.3): the nodes
    POST to openwindow directly, so the HTTP client must be injectable for
    the FakeRemote-backed tests; defaults construct real ones. The saver
    is passed in — the lifespan owns the connection's context (exiting it
    IS the shutdown; there is no close())."""
    settings = settings or get_settings()
    http = http if http is not None else httpx.AsyncClient()
    graph, _nodes = build_graph(
        db=db, llm=llm, retriever=retriever, client=client,
        settings=settings, http=http,
    )
    return graph.compile(checkpointer=saver)