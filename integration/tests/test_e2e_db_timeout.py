"""E2E real DB-timeout loop (live, no mocks).

A real GET /test/db-delay?delay=5 executes SELECT pg_sleep(5) through the
person-api session on real PostgreSQL; the DB_QUERY_TIMEOUT guard returns a
real 504, the error reporter sends it to Sentinel, the real LLM produces a
non-fallback RCA, and openwindow ingests an incident whose roi carries the
full v2 field set. The roi lands on the incident's terminal path: a terminal
analyze (MANUAL_REVIEW, or inline AUTO) writes it back during the run, while
the harness's CONFIDENCE_AUTO_THRESHOLD=1.1 pauses whitelisted actions at
APPROVAL_REQUIRED — the test drives that paused path through the decision
proxy, then asserts the write-back. After the 504 drains, live pool telemetry
is back to baseline. A delay under the timeout (control) produces a 200 and
no incident.
"""

import asyncio
import time

import httpx

from e2e_helpers import (
    FALLBACK_ROOT_CAUSE,
    POLL_BUDGET,
    POLL_INTERVAL,
    ROI_V2_FIELDS,
    approve_via_proxy,
    control_auth_headers,
    find_approval_for_incident,
    incident_raw_log,
    incidents_matching,
    poll_incident_with_roi,
    raw_trace,
    traces_for_request_ids,
)

# v2 ingest posts target_resource = the incident's service — no path suffix.
TARGET_RESOURCE = "person-api"


# The fault-triggered analysis rides the reporter -> analyze -> LLM path, and
# Sentinel serializes its single LLM: under a backlog of analyses (a flood's
# worth of reporter events, repair retries, prior tests' stragglers) the
# incident can land minutes after the 504. 60s starved a real incident in the
# first full-suite run; 300s matches force_approval's retry philosophy — every
# wait here is a real graph run with a real LLM call, not a local assert.
DB_TIMEOUT_POLL_BUDGET = 300.0
# Per-attempt poll window inside DB_TIMEOUT_POLL_BUDGET; the test re-injects
# across attempts (see the retry loop in the test body) because a citation-
# flaked analyze's RCA text converges with a prior test's flaked incident and
# openwindow's 10-minute (root_cause, target_resource) guard coalesces the
# ingest into that leftover — a row this trace-keyed poll can never see.
# 25s is ~10x the observed ingest latency (the ingest lands ~1-2s after the
# 504); a late-landing attempt's incident is still caught by later windows
# because trace_values accumulates. A 60s window fit only 5 draws in the
# budget and the flake rate ran ~4/5 — 25s fits ~11.
DB_TIMEOUT_POLL_WINDOW = 25.0


async def _poll_for_db_timeout_incident(ow: httpx.AsyncClient, trace_values: set[str], before_ids: set[str], budget: float = DB_TIMEOUT_POLL_BUDGET) -> dict:
    deadline = time.monotonic() + budget
    last: dict | None = None
    while time.monotonic() < deadline:
        data = (await ow.get("/dashboard/data/")).json()
        last = data
        # v8: the poll rows are light — incidents_matching fetches each
        # target-matching candidate's raw log from the evidence endpoint and
        # attaches it, so the trace check reads inc["raw_log"] as before.
        for inc in await incidents_matching(ow, data["incidents"], TARGET_RESOURCE, "status=504"):
            if str(inc["id"]) in before_ids:
                continue
            trace = raw_trace(inc["raw_log"])
            if trace and trace in trace_values and inc.get("root_cause") != FALLBACK_ROOT_CAUSE:
                return inc
        await asyncio.sleep(POLL_INTERVAL)
    raise AssertionError(
        f"no real-LLM 504 incident within {budget}s; last dashboard data: "
        f"{str(last)[:2000] if last else '<none>'}"
    )


async def test_db_timeout_504_produces_rca_incident_with_roi(live_stack: dict):
    person_api = live_stack["person_api"]
    sentinel = live_stack["sentinel"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(base_url=person_api, timeout=30.0) as api, httpx.AsyncClient(
        base_url=sentinel, timeout=120.0, headers=control_auth_headers(live_stack["control_token"])
    ) as sent, httpx.AsyncClient(base_url=openwindow, timeout=30.0) as ow:
        pool = (await api.get("/api/v1/telemetry/pool")).json()
        assert pool["concurrency_in_use"] == 0, f"expected drained limiter before injection: {pool}"
        before = (await ow.get("/dashboard/data/")).json()
        before_ids = {str(i["id"]) for i in before["incidents"]}

        # One injection can be swallowed by the guard: retry until a fresh
        # row lands — force_approval's retry philosophy applied to the
        # injection instead of the analyze. trace_values accumulates across
        # attempts so an earlier attempt's incident landing late still counts.
        deadline = time.monotonic() + DB_TIMEOUT_POLL_BUDGET
        trace_values: set[str] = set()
        incident: dict | None = None
        last_failure = "<no attempts made>"
        while time.monotonic() < deadline and incident is None:
            resp = await api.get("/test/db-delay?delay=5", timeout=15.0)
            assert resp.status_code == 504, f"expected a real 504 from the DB timeout guard, got {resp.status_code}: {resp.text}"
            assert "timeout" in resp.text and "pg_sleep" in resp.text, f"504 body must carry the timeout signature: {resp.text}"

            request_id = resp.headers["x-request-id"]
            traces = traces_for_request_ids(live_stack["logs"], [request_id])
            trace_values.update(traces.values())

            for _ in range(20):
                pool = (await api.get("/api/v1/telemetry/pool")).json()
                if pool["concurrency_in_use"] == 0:
                    break
                await asyncio.sleep(0.5)
            assert pool["concurrency_in_use"] == 0, f"concurrency leak after the 504 drain: {pool}"

            try:
                incident = await _poll_for_db_timeout_incident(
                    ow,
                    trace_values,
                    before_ids,
                    budget=max(1.0, min(DB_TIMEOUT_POLL_WINDOW, deadline - time.monotonic())),
                )
            except AssertionError as exc:
                last_failure = str(exc)

        assert incident is not None, last_failure

        raw = incident["raw_log"]
        assert "status=504" in raw and "timeout" in raw, "incident raw evidence must carry the 504 timeout signature"
        trace = raw_trace(raw)
        assert trace in trace_values, "incident must reference the injected 504's real trace id"
        assert incident["root_cause"] != FALLBACK_ROOT_CAUSE
        assert incident["root_cause"].strip()

        # The roi lands on the incident's terminal path. Poll for the inline
        # write-back first (ingest precedes finalize's write-back by a hair —
        # a terminal analyze may not have flushed yet); when the run is
        # paused at APPROVAL_REQUIRED instead (the harness's threshold 1.1
        # guarantees it for whitelisted actions), the approval row exists and
        # the decision proxy resumes the graph to finalize.
        try:
            incident = await poll_incident_with_roi(ow, str(incident["id"]), budget=20.0)
        except AssertionError:
            item = await find_approval_for_incident(sent, incident["root_cause"])
            decision = await approve_via_proxy(ow, item["thread_id"])
            assert decision.status_code == 200, f"decision proxy failed: {decision.text[:500]}"
            incident = await poll_incident_with_roi(ow, str(incident["id"]))

    roi = incident["roi"]
    assert isinstance(roi, dict) and roi, f"incident must carry a valid roi object: {roi!r}"
    missing = ROI_V2_FIELDS - set(roi)
    assert not missing, f"roi is missing v2 fields: {sorted(missing)}"
    assert roi["manual_base_minutes"] > 0, "the manual-triage base must be positive"
    assert roi["agent_seconds"] >= 0
    assert roi["tool_seconds"] >= 0
    assert roi["approval_wait_seconds"] >= 0
    assert roi["distinct_error_signatures"] >= 1
    assert roi["distinct_services"] >= 1
    saved = roi["time_saved_minutes"]
    assert isinstance(saved, (int, float)) and saved > 0, f"time_saved_minutes must be > 0, got {saved!r}"
    # The stored roi always carries the pre-write-back status (finalize POSTs
    # the roi BEFORE flipping the flag — v2's honest record).
    assert roi["writeback_status"] == "not_attempted"


async def test_db_delay_under_timeout_control_yields_no_incident(live_stack: dict):
    person_api = live_stack["person_api"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(base_url=person_api, timeout=30.0) as api, httpx.AsyncClient(
        base_url=openwindow, timeout=10.0
    ) as ow:
        resp = await api.get("/test/db-delay?delay=0.3", timeout=10.0)
        assert resp.status_code == 200, f"delay under DB_QUERY_TIMEOUT must return 200, got {resp.status_code}"
        request_id = resp.headers["x-request-id"]

        for _ in range(4):
            data = (await ow.get("/dashboard/data/")).json()
            # v8: raw_log left the poll wire — fetched from the evidence
            # endpoint per incident (cached per id within a round).
            raw_logs: dict[str, str] = {}
            for inc in data["incidents"]:
                if str(inc["id"]) not in raw_logs:
                    raw_logs[str(inc["id"])] = await incident_raw_log(ow, inc["id"]) or ""
                assert request_id not in raw_logs[str(inc["id"])], (
                    "a 200 control request must never be reported or become an incident"
                )
            await asyncio.sleep(2.0)

        pool = (await api.get("/api/v1/telemetry/pool")).json()
        assert pool["concurrency_in_use"] == 0, f"limiter must be drained after the control request: {pool}"