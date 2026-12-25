"""CLI — ``python -m aiops_sentinel`` (D11 layout).

Exit-code contract: 0 success, 1 guarded refusal (the CLI's vocabulary for
what HTTP answers 4xx — a refusal the guards produced: an endpoint core's
400/404/409, input-validation failures on ``analyze``), 2 runtime failure
(anything unexpected — ``main()``'s guard turns it into a one-line error,
never a traceback wall). Task 3.3 landed ``preflight``; Task 5.2 added
``reindex``; Task 5.4e completes the surface with ``analyze``,
``approvals``, ``acknowledge``, ``reconcile`` and ``retry`` per the design's
CLI table. All output is line-oriented (pipe-friendly; the v1 ``rich``-free
stance kept — the dep is dropped in D11).

The module scope stays stdlib-only: the graph stack (langgraph, mcp,
fastapi, httpx, aiosqlite) is lazy-imported INSIDE each command body — the
``cmd_reindex`` pattern — so ``import aiops_sentinel.cli`` (and argparse
``--help``) pulls nothing heavy. The v2 mutation subcommands share their
logic with the HTTP surface through the endpoint cores in ``api.py``
(``acknowledge_core`` / ``reconcile_core`` / ``retry_core``) and the
analysis derivation helpers (``_derive_incident`` / ``_thread_id_for``) —
one source of truth (the ``compose_execute_decision`` precedent).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone

EXIT_OK = 0
EXIT_PREFLIGHT = 1  # guarded refusal / preflight-settings failure
EXIT_RUNTIME = 2  # runtime failure


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aiops_sentinel",
        description="AI Ops Sentinel v2 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight", help="validate the configured model is served (exit 0/1)")
    sub.add_parser(
        "reindex",
        help="force a wholesale RAG index rebuild from all corpus sources (exit 0/2)",
    )
    p = sub.add_parser(
        "analyze",
        help="run the graph on a real event file; prints terminal state + thread_id",
    )
    p.add_argument(
        "--file",
        required=True,
        help="path to the event JSON (the AnalyzeRequest wire shape)",
    )
    p = sub.add_parser(
        "approvals",
        help="list approval rows (--status: comma-separated, default PENDING)",
    )
    p.add_argument(
        "--status",
        default="PENDING",
        help="comma-separated approval statuses (parsed exactly like the "
        "endpoint's ?status=)",
    )
    p = sub.add_parser(
        "acknowledge",
        help="record manual handling of an incident (same lifecycle as "
        "POST /api/v1/approvals/{thread_id}/acknowledge)",
    )
    p.add_argument("--thread", required=True, help="approval thread_id (incident-...)")
    p.add_argument("--by", required=True, help="who handled it (name)")
    p.add_argument("--note", default=None, help="optional note (<=1000 chars)")
    p = sub.add_parser(
        "reconcile",
        help="run the action's reconcile handler against the target; "
        "prints verdict + updated operation status (same as POST /reconcile)",
    )
    p.add_argument("--operation", required=True, help="operation_id (op-...)")
    p = sub.add_parser(
        "retry",
        help="re-invoke the frozen action under the same operation (same "
        "as POST /retry); prints updated operation + attempt record",
    )
    p.add_argument("--operation", required=True, help="operation_id (op-...)")
    return parser


def cmd_preflight() -> int:
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.llm.preflight import ModelNotServed, check_model_served

    settings = get_settings()
    try:
        asyncio.run(check_model_served(settings))
    except ModelNotServed as exc:
        print(f"preflight FAILED: {exc}", file=sys.stderr)
        return EXIT_PREFLIGHT
    print(f"preflight OK: {settings.QWEN_MODEL} is served at {settings.QWEN_BASE_URL}")
    return EXIT_OK


def cmd_reindex() -> int:
    """D5 (Task 5.2): force a wholesale index rebuild. Best-effort per
    source — a degraded source is reported in ``sources_failed``, not an
    error exit; only a store/settings failure is a runtime error (exit 2,
    via main's guard)."""
    import json

    from aiops_sentinel.config import get_settings
    from aiops_sentinel.rag.index import build_rag_index
    from aiops_sentinel.store.db import open_store

    settings = get_settings()

    async def _run() -> dict:
        db = await open_store(settings.STATE_DB_PATH)
        try:
            return await build_rag_index(db, settings, force=True)
        finally:
            await db.close()

    report = asyncio.run(_run())
    print(json.dumps(report))
    return EXIT_OK


def cmd_analyze(
    path: str,
    *,
    settings=None,
    llm=None,
    http=None,
) -> int:
    """``analyze --file event.json`` — runs the graph ONCE on a real event
    file (the JSON body the reporter would POST — the AnalyzeRequest wire
    shape; v1's hardcoded-sample ``main.py`` replaced) and prints the
    terminal state + thread_id. The wiring mirrors the API's lifespan: real
    store, Fts5Retriever, MCP server over the real tool handlers,
    checkpointer saver, compiled graph. ``settings``/``llm``/``http`` are
    injection seams for tests (StubLLM / MockTransport-backed client) —
    ``main()`` passes none."""
    import json
    from pathlib import Path

    from fastapi import HTTPException  # lazy — module scope stays stdlib-only
    from pydantic import ValidationError

    from aiops_sentinel.api import _derive_incident, _thread_id_for
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.graph.state import AnalyzeRequest, PolicyDecision
    from aiops_sentinel.graph.workflow import DURABILITY, compile_graph, make_saver
    from aiops_sentinel.llm.client import QwenStructuredLLM
    from aiops_sentinel.rag.index import Fts5Retriever
    from aiops_sentinel.tools.mcp_adapter import build_mcp_server
    from aiops_sentinel.tools.registry import ToolDeps

    settings = settings if settings is not None else get_settings()

    # Input validation FIRST — before any infrastructure is touched (the
    # endpoint's ordering: derivation precedes graph access). A malformed
    # file, schema, or timestamp is a guarded refusal (exit 1), not a crash.
    try:
        req = AnalyzeRequest.model_validate(json.loads(Path(path).read_text()))
    except OSError as exc:
        print(f"event file unreadable: {exc}", file=sys.stderr)
        return EXIT_PREFLIGHT
    except (ValueError, ValidationError) as exc:
        # json.JSONDecodeError and Pydantic's ValidationError are both
        # ValueError subclasses — one guard, one message.
        print(f"malformed event file: {exc}", file=sys.stderr)
        return EXIT_PREFLIGHT

    try:
        incident = _derive_incident(req)  # malformed timestamp -> HTTP 400
    except HTTPException as exc:
        print(f"refused: {exc.detail}", file=sys.stderr)
        return EXIT_PREFLIGHT
    thread_id = _thread_id_for(incident.fingerprint)

    import aiosqlite
    import httpx
    from mcp.client.client import Client

    from aiops_sentinel.store.db import open_store

    llm = llm if llm is not None else QwenStructuredLLM(settings)
    own_http = http is None
    http = http if http is not None else httpx.AsyncClient()

    async def _run() -> dict:
        db = await open_store(settings.STATE_DB_PATH)
        try:
            retriever = Fts5Retriever(db)
            deps = ToolDeps(
                db=db, settings=settings, http=http, retriever=retriever
            )
            server = build_mcp_server(lambda: deps)
            async with Client(server, raise_exceptions=True) as client:
                # The saver connection's lifecycle is owned HERE (D4) — the
                # same wiring the API's lifespan and the test harness use.
                async with aiosqlite.connect(
                    str(settings.STATE_DB_PATH)
                ) as saver_conn:
                    saver = make_saver(saver_conn)
                    await saver.setup()
                    graph = compile_graph(
                        db, llm, retriever, client, saver,
                        http=http, settings=settings,
                    )
                    return await graph.ainvoke(
                        {
                            "thread_id": thread_id,
                            "incident": incident.model_dump(mode="json"),
                            # v3 D1 — stamp the server clock at analyze
                            # entry: the basis of ROI's agent_seconds (the
                            # event's own timestamp is never the basis).
                            "received_at": datetime.now(timezone.utc),
                        },
                        config={"configurable": {"thread_id": thread_id}},
                        durability=DURABILITY,  # the module constant, never retyped (D4)
                    )
        finally:
            await db.close()
            if own_http:
                await http.aclose()

    result = asyncio.run(_run())

    print(f"thread_id={thread_id}")
    if "__interrupt__" in result:
        # Paused at the gate's APPROVAL_REQUIRED branch — the thread is NOT
        # terminal; the approval row is guaranteed present (D4 rule 1).
        print("state=PAUSED_APPROVAL_REQUIRED")
    else:
        policy = PolicyDecision.model_validate(result["policy"])
        print(f"state={policy.mode}")
        if result.get("incident_id") is not None:
            print(f"incident_id={result['incident_id']}")
    return EXIT_OK


def cmd_approvals(status: str = "PENDING", *, settings=None) -> int:
    """``approvals --status PENDING`` — lists approval rows. The status
    filter parses EXACTLY like the endpoint's ``?status=`` (comma-separated
    list; empty/PENDING default — ``_approval_status_tuple``, one parser,
    one semantics: an empty list never means "every row")."""
    from aiops_sentinel.api import _approval_status_tuple
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.store.approvals import list_approvals
    from aiops_sentinel.store.db import open_store

    settings = settings if settings is not None else get_settings()
    statuses = _approval_status_tuple(status)

    async def _run():
        db = await open_store(settings.STATE_DB_PATH)
        try:
            return await list_approvals(db, statuses=statuses)
        finally:
            await db.close()

    rows = asyncio.run(_run())
    if not rows:
        print("no approvals")
        return EXIT_OK
    for row in rows:
        print(
            f"thread_id={row['thread_id']} status={row['status']} "
            f"service={row['service']} action={row['action']} "
            f"target={row['target']} created_at={row['created_at']} "
            f"expires_at={row['expires_at']}"
        )
    return EXIT_OK


def cmd_acknowledge(
    thread_id: str,
    *,
    by: str,
    note: str | None = None,
    settings=None,
) -> int:
    """``acknowledge --thread ... --by NAME [--note ...]`` — the same
    lifecycle as ``POST /api/v1/approvals/{thread_id}/acknowledge``
    (``acknowledge_core``): records that the operator handled the incident
    manually WITHOUT approving execution — never resumes the graph, never
    writes incident status (D9). Prints the lifecycle outcome (F3). Every
    valid request lands (the endpoint answers 200 for NOT_FOUND / EXPIRED /
    ALREADY_DECIDED too), so the exit code is 0 unless the body is invalid
    (guarded refusal, exit 1) or something unexpected happens (exit 2)."""
    from pydantic import ValidationError

    from aiops_sentinel.api import acknowledge_core
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.graph.state import AcknowledgeRequest
    from aiops_sentinel.store.db import open_store

    settings = settings if settings is not None else get_settings()

    # Body validation before any store access — the endpoint's 422 equivalent.
    try:
        body = AcknowledgeRequest(acknowledged_by=by, note=note)
    except ValidationError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_PREFLIGHT

    async def _run():
        db = await open_store(settings.STATE_DB_PATH)
        try:
            return await acknowledge_core(db, thread_id, body)
        finally:
            await db.close()

    resp = asyncio.run(_run())
    print(f"status={resp.status}")
    print(resp.detail)
    return EXIT_OK


def cmd_reconcile(operation_id: str, *, settings=None, http=None) -> int:
    """``reconcile --operation op-...`` — the same lifecycle as
    ``POST /api/v1/operations/{operation_id}/reconcile``
    (``reconcile_core``): runs the action's declared reconcile handler
    against the authoritative target and records the verdict through
    guarded transitions. Prints verdict + updated operation status (D14).
    Guarded refusals (unknown id -> 404, non-UNKNOWN -> 409) exit 1; a
    verdict of ``unknown`` (target unreachable, state uninterpretable) is
    a SUCCESSFUL reconcile — exit 0, the verdict says it all."""
    from fastapi import HTTPException  # lazy — module scope stays stdlib-only

    from aiops_sentinel.api import reconcile_core
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.rag.index import Fts5Retriever
    from aiops_sentinel.store.db import open_store
    from aiops_sentinel.tools.registry import ToolDeps

    settings = settings if settings is not None else get_settings()
    own_http = http is None

    async def _run():
        import httpx

        client = http if http is not None else httpx.AsyncClient()
        db = await open_store(settings.STATE_DB_PATH)
        try:
            deps = ToolDeps(
                db=db, settings=settings, http=client, retriever=Fts5Retriever(db)
            )
            return await reconcile_core(db, deps, operation_id)
        finally:
            if own_http:
                await client.aclose()
            await db.close()

    try:
        resp = asyncio.run(_run())
    except HTTPException as exc:
        print(f"refused: {exc.detail}", file=sys.stderr)
        return EXIT_PREFLIGHT

    import json

    print(f"operation_id={resp.operation.operation_id}")
    print(f"verdict={resp.verdict}")
    print(f"operation_status={resp.operation.status}")
    print(f"evidence={json.dumps(resp.evidence)}")
    print(f"reconciled_at={resp.reconciled_at.isoformat()}")
    return EXIT_OK


def cmd_retry(operation_id: str, *, settings=None, http=None) -> int:
    """``retry --operation op-...`` — the same lifecycle as
    ``POST /api/v1/operations/{operation_id}/retry`` (``retry_core``):
    re-invokes the FROZEN action through the same in-process tool handler
    (single invocation path, D6), writing attempt N+1 under the SAME
    operation. Prints the updated operation + attempt record (D14).
    Guarded refusals (unknown id, non-eligible status, missing
    authorization) exit 1; a retry that fails again is a successful CLI run
    with the updated record — the endpoint answers 200, so does this."""
    from fastapi import HTTPException  # lazy — module scope stays stdlib-only

    from aiops_sentinel.api import retry_core
    from aiops_sentinel.config import get_settings
    from aiops_sentinel.rag.index import Fts5Retriever
    from aiops_sentinel.store.db import open_store
    from aiops_sentinel.tools.registry import ToolDeps

    settings = settings if settings is not None else get_settings()
    own_http = http is None

    async def _run():
        import httpx

        client = http if http is not None else httpx.AsyncClient()
        db = await open_store(settings.STATE_DB_PATH)
        try:
            deps = ToolDeps(
                db=db, settings=settings, http=client, retriever=Fts5Retriever(db)
            )
            return await retry_core(db, deps, operation_id)
        finally:
            if own_http:
                await client.aclose()
            await db.close()

    try:
        resp = asyncio.run(_run())
    except HTTPException as exc:
        print(f"refused: {exc.detail}", file=sys.stderr)
        return EXIT_PREFLIGHT

    print(f"operation_id={resp.operation.operation_id}")
    print(f"operation_status={resp.operation.status}")
    print(f"attempt_id={resp.attempt.execution_id}")
    print(f"attempt_no={resp.attempt.attempt_no}")
    print(f"attempt_status={resp.attempt.status}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "preflight":
            return cmd_preflight()
        if args.command == "reindex":
            return cmd_reindex()
        if args.command == "analyze":
            return cmd_analyze(args.file)
        if args.command == "approvals":
            return cmd_approvals(args.status)
        if args.command == "acknowledge":
            return cmd_acknowledge(args.thread, by=args.by, note=args.note)
        if args.command == "reconcile":
            return cmd_reconcile(args.operation)
        if args.command == "retry":
            return cmd_retry(args.operation)
    except Exception as exc:  # runtime failure — exit 2, never a traceback wall
        print(f"runtime error: {exc}", file=sys.stderr)
        return EXIT_RUNTIME
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())