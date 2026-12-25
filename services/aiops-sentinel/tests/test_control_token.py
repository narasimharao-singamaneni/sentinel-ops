"""v4 Task 1.1 — the control-plane token gate (design D1/D2).

Every mutator (analyze, execute, acknowledge, reconcile, retry) rides
``Authorization: Bearer <CONTROL_TOKEN>``; the gate is ONE dependency
(``api.require_control_token``) attached route-level, so it runs BEFORE
body validation — an unauthenticated caller never learns the schema.

Semantics under test (the spec delta's scenarios, verbatim):

- unconfigured server -> **503**, detail NAMES ``SENTINEL_CONTROL_TOKEN``
  (fail closed AND visible — a misconfiguration never masquerades as a
  caller problem);
- missing / mismatched / malformed credential -> **401**, zero side
  effects (the graph is never invoked, the store never written);
- valid credential -> **200**, the mutator behaves exactly as before;
- GET routes never consult the token (configured, unconfigured, wrong
  credential — all 200);
- the scheme match is case-insensitive (``bearer`` == ``Bearer``).

Handler side: the execution handler presents the Bearer header to
person-api when ``CONTROL_TOKEN`` is configured; unconfigured, no header
rides and person-api fail-closes on its own side (the chain stays closed).

Harness: conftest's ``api_client`` (rides the configured token by default)
and ``anon_client`` (presents nothing); ``settings.CONTROL_TOKEN`` is
flipped per test where the matrix demands it. Zero mocks (D12).
"""

from __future__ import annotations

import httpx

from aiops_sentinel import api
from aiops_sentinel.store.operations import write_reconcile
from aiops_sentinel.tools.models import ExecuteRemediationIn
from aiops_sentinel.tools.registry import build_registry

from conftest import CONTROL_TOKEN, DEFAULT_THREAD, person_api_cache
from test_api_contract import REPORTER_BODY, StubGraph, _terminal_result

# A well-formed but nonexistent operation id — the auth gate answers
# before any handler runs, so no seeding is needed for the 503/401 sweeps.
GHOST_OP = "op-" + "0" * 32


def _mutators() -> list[tuple[str, dict]]:
    """The five gated mutators, one representative request each."""
    return [
        ("/api/v1/analyze", {"json": REPORTER_BODY}),
        (
            "/api/v1/execute",
            {
                "json": {
                    "thread_id": DEFAULT_THREAD,
                    "approved": True,
                    "approved_by": "operator@test",
                }
            },
        ),
        (
            f"/api/v1/approvals/{DEFAULT_THREAD}/acknowledge",
            {"json": {"acknowledged_by": "operator@test"}},
        ),
        (f"/api/v1/operations/{GHOST_OP}/reconcile", {}),
        (f"/api/v1/operations/{GHOST_OP}/retry", {}),
    ]


# ---------------------------------------------------------------------------
# 503 — unconfigured server fails closed, naming the env var
# ---------------------------------------------------------------------------


async def test_unconfigured_server_answers_503_naming_env_var_per_mutator(
    api_client, settings
):
    """CONTROL_TOKEN unset -> every mutator 503s, detail names
    SENTINEL_CONTROL_TOKEN. The credential in the header is irrelevant —
    the configuration check comes first (a misconfiguration must never
    masquerade as a caller problem)."""
    settings.CONTROL_TOKEN = None
    for url, kwargs in _mutators():
        resp = await api_client.post(url, **kwargs)
        assert resp.status_code == 503, url
        assert "SENTINEL_CONTROL_TOKEN" in resp.json()["detail"], url


async def test_unconfigured_server_503_precedes_body_validation(api_client, settings):
    """Even a schema-invalid body answers 503 (not 422) — the gate runs
    before body validation, so an unauthenticated caller never learns the
    schema."""
    settings.CONTROL_TOKEN = None
    resp = await api_client.post("/api/v1/analyze", json={})
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# 401 — missing / mismatched / malformed credentials
# ---------------------------------------------------------------------------


async def test_missing_credential_answers_401_per_mutator(anon_client, settings):
    """No Authorization header at all -> 401 on every mutator."""
    for url, kwargs in _mutators():
        resp = await anon_client.post(url, **kwargs)
        assert resp.status_code == 401, url


async def test_missing_credential_never_invokes_the_graph(anon_client, settings):
    """401 carries ZERO side effects: the graph is never invoked (the
    gate sits in front of the handler)."""
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    resp = await anon_client.post("/api/v1/analyze", json=REPORTER_BODY)
    assert resp.status_code == 401
    assert stub.invokes == []


async def test_mismatched_credential_answers_401_per_mutator(api_client, settings):
    """A well-formed but wrong token -> 401 on every mutator (per-request
    header overrides the client default)."""
    for url, kwargs in _mutators():
        resp = await api_client.post(
            url, headers={"Authorization": "Bearer not-the-token"}, **kwargs
        )
        assert resp.status_code == 401, url


async def test_malformed_credential_answers_401(api_client, settings):
    """The malformed shapes: bare token (no scheme), wrong scheme, scheme
    with no credential, near-miss token."""
    for header in (
        CONTROL_TOKEN,  # no scheme at all
        f"Token {CONTROL_TOKEN}",  # wrong scheme
        "Bearer",  # scheme, no credential
        f"bearer {CONTROL_TOKEN[:-1]}",  # case-insensitive scheme, wrong token
    ):
        resp = await api_client.post(
            "/api/v1/analyze",
            json=REPORTER_BODY,
            headers={"Authorization": header},
        )
        assert resp.status_code == 401, header


# ---------------------------------------------------------------------------
# 200 — the valid credential opens each mutator
# ---------------------------------------------------------------------------


async def test_analyze_with_valid_token_returns_200(api_client, settings):
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    resp = await api_client.post("/api/v1/analyze", json=REPORTER_BODY)
    assert resp.status_code == 200
    assert len(stub.invokes) == 1  # the graph ran exactly once


async def test_analyze_lowercase_bearer_scheme_accepted(api_client, settings):
    """Scheme matching is case-insensitive (RFC 7235 §2.1 posture)."""
    stub = StubGraph(_terminal_result("MANUAL_REVIEW"))
    api.app.state.graph = stub
    resp = await api_client.post(
        "/api/v1/analyze",
        json=REPORTER_BODY,
        headers={"Authorization": f"bearer {CONTROL_TOKEN}"},
    )
    assert resp.status_code == 200


async def test_execute_with_valid_token_returns_200(api_client, settings):
    """NOT_FOUND rides 200 (the never-5xx lifecycle) — the point is the
    gate let the request through to the handler."""
    api.app.state.graph = None
    resp = await api_client.post(
        "/api/v1/execute",
        json={
            "thread_id": "incident-" + "0" * 16 + "-deadbeef",
            "approved": True,
            "approved_by": "operator@test",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "NOT_FOUND"


async def test_acknowledge_with_valid_token_returns_200(api_client, settings):
    resp = await api_client.post(
        f"/api/v1/approvals/{DEFAULT_THREAD}/acknowledge",
        json={"acknowledged_by": "operator@test"},
    )
    assert resp.status_code == 200  # NOT_FOUND outcome, still 200


async def test_reconcile_with_valid_token_returns_200(
    api_client, db, remote, deps, seed_operation, ts
):
    """The real reconcile core behind the gate: UNKNOWN operation, frozen
    baseline == live counter -> not_applied verdict, 200."""
    op_id = await seed_operation(status="UNKNOWN")
    await write_reconcile(
        db, op_id, verdict={"applied": False, "evidence": {"probe": "seed"}}
    )
    api.app.state.tool_deps = deps
    remote.route(
        "GET", "/api/v1/telemetry/cache", lambda req: person_api_cache(flush_count=3)
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/reconcile")
    assert resp.status_code == 200
    assert resp.json()["verdict"] == "not_applied"


async def test_retry_with_valid_token_returns_200(
    api_client, db, remote, deps, seed_approval, seed_operation, ts
):
    """The real retry core behind the gate: UNKNOWN + stored not_applied
    + APPROVED authorization -> attempt 2 through the REAL handler."""
    op_id = await seed_operation(status="UNKNOWN")
    await seed_approval()
    await write_reconcile(
        db, op_id, verdict={"applied": False, "evidence": {"probe": "seed"}}
    )
    api.app.state.tool_deps = deps
    remote.route(
        "POST",
        "/api/v1/remediation/flush_cache",
        lambda req: httpx.Response(200, json={"applied": True, "applied_at": ts(0)}),
    )
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 200
    assert resp.json()["operation"]["status"] == "SUCCEEDED"


# ---------------------------------------------------------------------------
# GETs never consult the token
# ---------------------------------------------------------------------------


async def test_get_routes_need_no_token_when_configured(anon_client, settings):
    """Read surface: uncredentialled GETs are 200 even with the token
    configured — and a WRONG credential on a GET changes nothing."""
    for url in (
        "/health",
        "/api/v1/executions",
        "/api/v1/operations",
        "/api/v1/approvals",
    ):
        resp = await anon_client.get(url)
        assert resp.status_code == 200, url
    resp = await anon_client.get(
        "/api/v1/approvals", headers={"Authorization": "Bearer nope"}
    )
    assert resp.status_code == 200


async def test_get_routes_survive_unconfigured_server(anon_client, settings):
    """The fail-closed posture guards MUTATORS only: GETs stay open even
    with no token configured (observability never depends on the secret)."""
    settings.CONTROL_TOKEN = None
    resp = await anon_client.get("/health")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Handler side — the execution handler presents the token to person-api
# ---------------------------------------------------------------------------


async def test_execute_handler_presents_bearer_when_configured(
    api_client, db, remote, deps, seed_approval, seed_operation, ts
):
    """The retry -> handler -> person-api chain: with CONTROL_TOKEN
    configured, the remediation POST carries ``Authorization: Bearer``."""
    op_id = await seed_operation(status="UNKNOWN")
    await seed_approval()
    await write_reconcile(
        db, op_id, verdict={"applied": False, "evidence": {"probe": "seed"}}
    )
    api.app.state.tool_deps = deps
    seen: dict = {}

    def responder(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"applied": True, "applied_at": ts(0)})

    remote.route("POST", "/api/v1/remediation/flush_cache", responder)
    resp = await api_client.post(f"/api/v1/operations/{op_id}/retry")
    assert resp.status_code == 200
    assert seen["authorization"] == f"Bearer {CONTROL_TOKEN}"


async def test_execute_handler_omits_header_when_unconfigured(
    db, remote, http, settings, retriever, seed_approval, seed_operation, ts
):
    """Unconfigured: no header rides (person-api fail-closes its own side —
    the chain stays closed). The handler is invoked directly here because
    the HTTP surface 503s before any handler runs."""
    from aiops_sentinel.tools.registry import ToolDeps

    settings.CONTROL_TOKEN = None
    op_id = await seed_operation(status="UNKNOWN")
    thread = await seed_approval()
    await write_reconcile(
        db, op_id, verdict={"applied": False, "evidence": {"probe": "seed"}}
    )
    deps = ToolDeps(db=db, settings=settings, http=http, retriever=retriever)
    seen: dict = {}

    def responder(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"applied": True, "applied_at": ts(0)})

    remote.route("POST", "/api/v1/remediation/flush_cache", responder)
    result = await build_registry()["execute_remediation"].handler(
        ExecuteRemediationIn(
            action="flush_cache",
            target="person-api",
            approval_id=thread,
        ),
        deps,
    )
    assert result.attempt["status"] == "SUCCEEDED"
    assert seen.get("authorization") is None  # no header when unconfigured