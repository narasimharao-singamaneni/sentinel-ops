"""E2E pool-exhaustion loop (live, no mocks).

12 concurrent real worker requests rejected with real 503 by the concurrency
limiter -> person-api error reporter -> Sentinel analyze (real LLM) -> openwindow
incident. The incident's evidence must carry the real OTel trace id captured
from the rejected 503's response/log output — v2 keeps that link in raw_log
(``trace_id=`` inline): trace citations ride the fallback path only, so the
live RCA's citations are chunk citations and the trace match is out-of-band.
If the LLM is down, the session fixture preflight skips the whole suite
(never a stand-in LLM).
"""

import asyncio
import json
import time

import httpx

from e2e_helpers import (
    ALLOWED_ACTIONS,
    FALLBACK_ROOT_CAUSE,
    POLL_BUDGET,
    POLL_INTERVAL,
    incident_raw_log,
    incidents_matching,
    raw_trace,
    traces_for_request_ids,
)

WORKERS_BASE = "/api/v1/active/workers"
HOLDERS = 10
FLOOD = 12
HOLDER_DELAY = 8.0

# v2 ingest posts target_resource = the incident's service — no path suffix
# (v1's "person-api:/path" shape died with the reporter payload rewrite).
TARGET_RESOURCE = "person-api"


async def _poll_for_incident(ow: httpx.AsyncClient, traces: dict[str, str], budget: float = POLL_BUDGET) -> dict:
    """Poll for an incident from our 503 batch whose raw_log carries its own
    real trace id and whose root cause came from the real LLM (not the
    manual-review fallback — a fallback ingested first must not end the search).
    """
    deadline = time.monotonic() + budget
    last: dict | None = None
    saw_fallback_candidate = False
    trace_values = set(traces.values())
    while time.monotonic() < deadline:
        data = (await ow.get("/dashboard/data/")).json()
        last = data
        # v8: the poll rows are light — incidents_matching fetches each
        # target-matching candidate's raw log from the evidence endpoint and
        # attaches it, so the marker/trace checks read inc["raw_log"] as before.
        for inc in await incidents_matching(ow, data["incidents"], TARGET_RESOURCE, "status=503"):
            trace = raw_trace(inc["raw_log"])
            if trace not in trace_values:
                continue
            if inc.get("root_cause") != FALLBACK_ROOT_CAUSE:
                return inc
            saw_fallback_candidate = True
        await asyncio.sleep(POLL_INTERVAL)
    raise AssertionError(
        f"no real-LLM 503 incident with a captured trace id within {budget}s"
        + (" (a fallback incident WAS ingested — LLM path failed under load)" if saw_fallback_candidate else "")
        + f"; last dashboard data: {json.dumps(last)[:2000] if last else '<none>'}"
    )


async def test_pool_exhaustion_503_produces_rca_incident(live_stack: dict):
    person_api = live_stack["person_api"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(base_url=person_api, timeout=30.0) as api, httpx.AsyncClient(
        base_url=openwindow, timeout=10.0
    ) as ow:
        created = await api.post(
            WORKERS_BASE, json={"name": f"e2e_pool_exhaustion_{int(time.time())}", "status": "active"}
        )
        assert created.status_code == 201, created.text
        worker_id = created.json()["id"]
        target_path = f"{WORKERS_BASE}/{worker_id}"

        before = (await ow.get("/dashboard/data/")).json()
        before_ids = {str(i["id"]) for i in before["incidents"]}

        holders = [
            asyncio.ensure_future(api.get(f"/test/delay?delay={HOLDER_DELAY}", timeout=30.0))
            for _ in range(HOLDERS)
        ]
        await asyncio.sleep(2.0)
        flood = await asyncio.gather(*[api.get(target_path, timeout=15.0) for _ in range(FLOOD)])
        holder_results = await asyncio.gather(*holders)
        assert all(r.status_code == 200 for r in holder_results)

        status_codes = [r.status_code for r in flood]
        rejected = [r for r in flood if r.status_code == 503]
        assert rejected, f"expected at least one real 503 from the limiter, got {status_codes}"
        assert any("Too many concurrent requests" in r.text for r in rejected)

        request_ids = [r.headers["x-request-id"] for r in rejected]
        assert all(request_ids), "every 503 response must echo X-Request-ID"
        traces = traces_for_request_ids(live_stack["logs"], request_ids)
        assert all(len(t) == 32 for t in traces.values())

        incident = await _poll_for_incident(ow, traces)

    assert str(incident["id"]) not in before_ids, "incident must be new, not pre-existing"
    raw = incident["raw_log"]
    trace = raw_trace(raw)
    assert trace is not None, "incident raw_log must carry a 32-hex trace id"
    assert trace in traces.values(), "incident evidence must reference a captured real 503 trace id"
    assert incident["root_cause"] != FALLBACK_ROOT_CAUSE, "root cause must come from the real LLM, not the fallback"
    assert incident["root_cause"].strip()
    # Citations may LEGITIMATELY be empty on this path: a degenerate live-LLM
    # response (e.g. a hallucinated chunk ref) has every citation dropped by
    # D5 validation, and D8 row 4 then forces manual_review — the incident
    # rides the fail-safe with zero citations BY DESIGN. The >=1-surviving-
    # chunk-citation guarantee is asserted in test_e2e_approve, where
    # APPROVAL_REQUIRED structurally requires it (an all-dropped RCA downgrades
    # to manual_review and never pauses). This test's guarantee is the real
    # fault -> real trace -> real-LLM incident chain, plus well-formed
    # citations whenever any are present.
    for citation in incident["citations"]:
        assert citation.get("kind") in {"trace", "chunk", "log"}, f"unknown citation kind: {citation!r}"
        assert citation.get("ref"), f"citation must name its ref: {citation!r}"
    # When the RCA proposed a whitelisted action, the frozen dry-run payload
    # rides the incident row; its action must be in the whitelist. (A
    # manual_review RCA legitimately carries no payload.)
    payload = incident.get("dry_run_payload")
    # A no-payload (manual_review) incident serializes as {} on the openwindow
    # dashboard, not null — only a non-empty payload carries an action to check.
    if payload:
        assert payload.get("action") in ALLOWED_ACTIONS - {"manual_review"}, (
            f"dry_run_payload action must be whitelisted: {payload!r}"
        )


async def test_le10_concurrent_control_yields_no_incident(live_stack: dict):
    person_api = live_stack["person_api"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(base_url=person_api, timeout=30.0) as api, httpx.AsyncClient(
        base_url=openwindow, timeout=10.0
    ) as ow:
        pool = (await api.get("/api/v1/telemetry/pool")).json()
        assert pool["concurrency_in_use"] == 0, f"limiter must be drained before the control run: {pool}"

        created = await api.post(
            WORKERS_BASE, json={"name": f"e2e_pool_control_{int(time.time())}", "status": "active"}
        )
        assert created.status_code == 201, created.text
        target_path = f"{WORKERS_BASE}/{created.json()['id']}"

        control = await asyncio.gather(*[api.get(target_path, timeout=15.0) for _ in range(10)])
        assert all(r.status_code == 200 for r in control), [r.status_code for r in control]
        # v2: every incident's target_resource is "person-api", so the v1
        # target-resource check proves nothing here — the reporter only fires
        # on 5xx, so the guarantee is that none of THESE requests' ids ever
        # land in an incident's raw_log (v2 raw_log carries request_id=).
        control_ids = [r.headers["x-request-id"] for r in control]
        assert all(control_ids), "every control response must echo X-Request-ID"

        for _ in range(4):
            data = (await ow.get("/dashboard/data/")).json()
            # v8: raw_log left the poll wire — each incident's log is fetched
            # from the evidence endpoint (cached per id within a round; a
            # never-reported control id can only appear in a log).
            raw_logs: dict[str, str] = {}
            for inc in data["incidents"]:
                if str(inc["id"]) not in raw_logs:
                    raw_logs[str(inc["id"])] = await incident_raw_log(ow, inc["id"]) or ""
                raw_log = raw_logs[str(inc["id"])]
                for rid in control_ids:
                    assert rid not in raw_log, (
                        "control set (<=10 concurrent, all 200) must never produce an incident"
                    )
            await asyncio.sleep(2.0)