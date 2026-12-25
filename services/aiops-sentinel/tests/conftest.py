"""Shared fixtures for the Task 4.1 tools suite.

D12 discipline: every double is a CONSTRUCTOR ARGUMENT (a tmp-file SQLite
store, an ``httpx.MockTransport`` client, a ``Retriever`` stub) — nothing
patches internals, no ``unittest.mock``. The store helpers seed rows through
the SAME store functions the graph paths use (approvals/operations/attempts),
so a test's seeded state is structurally identical to production state.
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
import pytest
import pytest_asyncio

from aiops_sentinel.config import Settings
from aiops_sentinel.store.db import open_store, utc_now_text
from aiops_sentinel.store.operations import finish_attempt, open_attempt
from aiops_sentinel.store.approvals import insert_approval_if_absent
from aiops_sentinel.store.operations import insert_operation_if_absent
from aiops_sentinel.tools.models import RetrievedChunk
from aiops_sentinel.tools.registry import ToolDeps


# ---------------------------------------------------------------------------
# Timestamps — the store's single format (YYYY-MM-DDTHH:MM:SS.mmmZ)
# ---------------------------------------------------------------------------


@pytest.fixture
def ts() -> Callable[[float], str]:
    """UTC timestamp text ``offset_seconds`` from now (store format)."""

    def _ts(offset_seconds: float = 0.0) -> str:
        moment = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

    return _ts


# ---------------------------------------------------------------------------
# Settings / store
# ---------------------------------------------------------------------------

# v4 D1 — the shared control-plane secret, configured for the whole suite so
# the mutator routes stay exercisable. Tests of the auth matrix itself
# override it (``settings.CONTROL_TOKEN = None`` for the fail-closed 503) and
# present explicit credentials; ``api_client`` rides the configured token by
# default, ``anon_client`` presents nothing.
CONTROL_TOKEN = "test-control-token"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        STATE_DB_PATH=tmp_path / "state" / "sentinel.sqlite",
        PERSON_API_URL="http://person.test",
        OPENWINDOW_URL="http://openwindow.test",
        # Short budget so the timeout -> UNKNOWN path is testable in ms.
        TOOL_TIMEOUT_SECONDS=0.5,
        # v4 D1 — configured by default (see CONTROL_TOKEN above); the auth
        # matrix tests flip it to None / present explicit credentials.
        CONTROL_TOKEN=CONTROL_TOKEN,
    )


@pytest_asyncio.fixture
async def db(settings):
    conn = await open_store(settings.STATE_DB_PATH)
    yield conn
    await conn.close()


# ---------------------------------------------------------------------------
# Remote doubles (person-api :8002 / openwindow :8003 via MockTransport)
# ---------------------------------------------------------------------------


class FakeRemote:
    """Programmable transport double. Arm routes per test:

        remote.route("GET", "/api/v1/telemetry/cache", httpx.Response(200, json={...}))
        remote.route("POST", "/api/v1/remediation/flush_cache", handler_fn)

    A handler fn receives the httpx.Request and returns an httpx.Response
    (or raises — e.g. ``httpx.ConnectError`` to simulate a dead target).
    Unarmed routes answer 500 with a detail naming the missing route, so an
    unexpected call fails loudly instead of silently passing.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._routes: dict[tuple[str, str], Any] = {}

    def route(self, method: str, path: str, responder: Any) -> None:
        self._routes[(method.upper(), path)] = responder

    def paths_called(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests]

    def transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            responder = self._routes.get((request.method, request.url.path))
            if responder is None:
                return httpx.Response(
                    500,
                    json={
                        "detail": (
                            f"FakeRemote: no route armed for "
                            f"{request.method} {request.url.path}"
                        )
                    },
                )
            if callable(responder):
                result = responder(request)
                # Responders may be sync OR async (the write-ahead probe
                # needs to read the store mid-call — that requires await).
                if inspect.isawaitable(result):
                    result = await result
                return result
            return responder

        return httpx.MockTransport(handler)


@pytest.fixture
def remote() -> FakeRemote:
    return FakeRemote()


@pytest_asyncio.fixture
async def http(remote):
    client = httpx.AsyncClient(transport=remote.transport())
    yield client
    await client.aclose()


# --- response builders -----------------------------------------------------


def ow_incident(
    *,
    incident_id: int = 1,
    root_cause: str = "cache exhaustion",
    target_resource: str = "person-api",
    status: str = "NEW",
    created_at: str | None = None,
    citations: list[dict] | None = None,
) -> dict:
    """One openwindow incident as /dashboard/data/ serializes it
    (views._incidents_payload, post-v8 light shape — verbatim).

    NO ``raw_log`` key: the v8 trim left it off the poll wire. A test that
    needs a log arms the evidence route instead (``arm_evidence``) — the
    handler-side fetch path (v9) reads logs from there, never from the
    poll row."""
    return {
        "id": incident_id,
        "root_cause": root_cause,
        "confidence": 0.9,
        "status": status,
        "target_resource": target_resource,
        "citations": citations if citations is not None else [],
        "dry_run_payload": None,
        "roi": None,
        "created_at": created_at if created_at is not None else utc_now_text(),
    }


def ow_payload(incidents: list[dict]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"counts": {}, "totals": {"time_saved_minutes": 0.0}, "incidents": incidents},
    )


def ow_raw_log(raw_log: str | None) -> httpx.Response:
    """The evidence endpoint's answer (views.dashboard_incident_raw_log):
    200 {"raw_log": text|null} — null rides for pruned/never-stored logs
    (the DB cannot distinguish the two, and the consumer must not claim to)."""
    return httpx.Response(200, json={"raw_log": raw_log})


def arm_evidence(remote: FakeRemote, logs: dict[int, str | None]) -> None:
    """Arm the per-incident evidence route for each ``id -> log text``
    (``None`` = pruned/never-stored). Ids not armed answer FakeRemote's
    loud 500 — an unexpected evidence fetch fails the test, not silently."""
    for inc_id, text in logs.items():
        remote.route("GET", f"/dashboard/incidents/{inc_id}/raw-log/", ow_raw_log(text))


def person_api_pool(reset_count: int = 0, **extra: Any) -> httpx.Response:
    payload = {
        "pool_size": 5,
        "checked_out": 0,
        "overflow": 0,
        "concurrency_max": 10,
        "concurrency_in_use": 0,
        "wait_timeout_ms": 5000,
        "reset_count": reset_count,
    }
    payload.update(extra)
    return httpx.Response(200, json=payload)


def person_api_cache(flush_count: int = 0, **extra: Any) -> httpx.Response:
    payload = {"hits": 3, "misses": 7, "entries": 2, "ttl": 60, "flush_count": flush_count}
    payload.update(extra)
    return httpx.Response(200, json=payload)


# ---------------------------------------------------------------------------
# Retriever stub (D5 protocol — Fts5Retriever swaps in at 5.2)
# ---------------------------------------------------------------------------


class StubRetriever:
    def __init__(self, chunks: list[RetrievedChunk] | None = None) -> None:
        self.chunks = chunks or []
        self.calls: list[tuple[str, int]] = []

    async def search(self, query: str, k: int) -> list[RetrievedChunk]:
        self.calls.append((query, k))
        return list(self.chunks)


@pytest.fixture
def retriever() -> StubRetriever:
    return StubRetriever()


# ---------------------------------------------------------------------------
# Injected deps
# ---------------------------------------------------------------------------


@pytest.fixture
def deps(db, settings, http, retriever) -> ToolDeps:
    return ToolDeps(db=db, settings=settings, http=http, retriever=retriever)


# ---------------------------------------------------------------------------
# API harness (Task 5.4) — the REAL app's routes, lifespan bypassed
# ---------------------------------------------------------------------------


@pytest.fixture
async def api_client(db, settings):
    """HTTP client against the production route handlers via ASGITransport.

    ASGITransport does not run lifespan events, so the boot wiring
    (preflight, graph compile, MCP session manager) is bypassed — the read
    endpoints under test touch only ``app.state.db``/``app.state.settings``.
    Slices that need more wire it themselves onto ``api.app.state`` (5.4b:
    the stub-injected graph; 5.4c: ``tool_deps``). The handlers are the
    real ones against a real tmp-file SQLite store — no mocking anywhere
    (D12); state is reassigned per test, so no cross-test leakage.

    v4 D1: when the settings carry a CONTROL_TOKEN, every request rides
    ``Authorization: Bearer <token>`` by default — the mutator gate is
    satisfied suite-wide without touching call sites. Per-request headers
    override it (the auth-matrix 401 cases), and ``anon_client`` is the
    no-credential surface."""
    from aiops_sentinel import api

    api.app.state.db = db
    api.app.state.settings = settings
    headers = {}
    if settings.CONTROL_TOKEN:
        headers["Authorization"] = f"Bearer {settings.CONTROL_TOKEN}"
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://sentinel.test", headers=headers
    ) as client:
        yield client


@pytest.fixture
async def anon_client(db, settings):
    """The api_client wiring WITHOUT the default Bearer header — presents
    no credential (v4 auth matrix: missing credential -> 401)."""
    from aiops_sentinel import api

    api.app.state.db = db
    api.app.state.settings = settings
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://sentinel.test"
    ) as client:
        yield client


# ---------------------------------------------------------------------------
# Store seeding — through the SAME store functions the graph paths use
# ---------------------------------------------------------------------------

DEFAULT_THREAD = "incident-" + "f" * 16 + "-" + "a1b2c3d4"


@pytest.fixture
async def seed_approval(db, ts, settings):
    """Seed an approval row via the store's insert-if-absent. Returns
    thread_id. Overrides pass through (status, action, target, mode,
    expires_at, ...)."""

    async def _seed(thread_id: str = DEFAULT_THREAD, **overrides: Any) -> str:
        fields: dict[str, Any] = {
            "thread_id": thread_id,
            "incident_fp": "f" * 16,
            "service": "person-api",
            "action": "flush_cache",
            "target": "person-api",
            "risk_class": "high",
            "confidence": 0.9,
            "mode": "approval",
            "status": "APPROVED",
            "trace_id": "trace-seed",
            "created_at": ts(-60),
            "expires_at": ts(1800),
            "decided_at": ts(-30),
            "approved_by": "operator@test",
        }
        fields.update(overrides)
        inserted = await insert_approval_if_absent(db, **fields)
        assert inserted, "seed_approval: row unexpectedly already present"
        return thread_id

    return _seed


@pytest.fixture
async def seed_operation(db, ts, settings):
    """Seed the gate's operation row (insert-if-absent, PENDING) with a
    frozen dry-run carrying the ``*_before`` reconcile baseline. Returns
    operation_id."""

    async def _seed(
        thread_id: str = DEFAULT_THREAD,
        *,
        action: str = "flush_cache",
        baseline: int = 3,
        **overrides: Any,
    ) -> str:
        if action == "flush_cache":
            preview = {
                "expected_effect": "seeded preview",
                "flush_count_before": baseline,
            }
        else:
            preview = {
                "expected_effect": "seeded preview",
                "reset_count_before": baseline,
            }
        dry_run = {
            "action": action,
            "target": "person-api",
            "preview": preview,
            "reversible": False,
            "approval_id": None,
        }
        fields: dict[str, Any] = {
            "thread_id": thread_id,
            "incident_fp": "f" * 16,
            "service": "person-api",
            "action": action,
            "target": "person-api",
            "risk_class": "high",
            "dry_run_json": json.dumps(dry_run),
            "model": settings.QWEN_MODEL,
            "approval_ref": thread_id,
            "status": "PENDING",
            "created_at": ts(-30),
        }
        fields.update(overrides)
        _inserted, op_id = await insert_operation_if_absent(db, **fields)
        return op_id

    return _seed


@pytest.fixture
async def seed_attempt(db, settings):
    """Seed a finished attempt on an operation (open + finish through the
    store functions) — the retry/short-circuit tests need attempt history.
    Returns the attempt dict as stored at open time, finished."""

    async def _seed(
        operation_id: str,
        thread_id: str = DEFAULT_THREAD,
        *,
        mode: str = "approved",
        status: str = "FAILED",
        result: dict | None = None,
        error: str | None = None,
    ) -> dict:
        attempt = await open_attempt(
            db, operation_id=operation_id, thread_id=thread_id, mode=mode
        )
        await finish_attempt(
            db, attempt["attempt_id"], status=status, result=result, error=error,
            duration_ms=42,
        )
        return attempt

    return _seed