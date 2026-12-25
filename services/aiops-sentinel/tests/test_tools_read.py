"""Read-tool handlers (Task 4.1): directly callable, annotated-model
returns, honest degradation (ToolError on unreachable sources — never
invented data)."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from aiops_sentinel.tools.handlers import (
    get_service_telemetry,
    get_trace_context,
    list_recent_incidents,
    query_runbook,
)
from aiops_sentinel.tools.models import (
    GetServiceTelemetryIn,
    GetTraceContextIn,
    ListRecentIncidentsIn,
    QueryRunbookIn,
    RetrievedChunk,
)
from aiops_sentinel.tools.registry import ToolError

from conftest import arm_evidence, ow_incident, ow_payload, person_api_cache, person_api_pool


# ---------------------------------------------------------------------------
# get_trace_context
# ---------------------------------------------------------------------------


async def test_get_trace_context_matches_raw_log_and_citations(remote, ts, deps):
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, created_at=ts(-60)),
                ow_incident(
                    incident_id=2,
                    citations=[{"trace_id": "trace-abc", "snippet": "s"}],
                    created_at=ts(-120),
                ),
                ow_incident(incident_id=3, created_at=ts(-180)),
            ]
        ),
    )
    # v9: logs ride from the evidence endpoint (the poll payload is light).
    # Incident 2's log is pruned (null) — a citation match with no excerpt.
    arm_evidence(
        remote,
        {
            1: "request_id=r1 trace_id=trace-abc :: 503 boom",
            2: None,
            3: "trace_id=trace-OTHER :: unrelated",
        },
    )
    out = await get_trace_context(GetTraceContextIn(trace_id="trace-abc"), deps)
    assert out.trace_id == "trace-abc"
    # Incidents 1 (raw_log match) and 2 (citation match) — in openwindow's
    # order; incident 3 (different trace) excluded.
    assert len(out.related_incidents) == 2
    # Same stored identity fields -> same deterministic fp.
    assert out.related_incidents[0].fp == out.related_incidents[1].fp
    # service/signature map from the STORED fields (target_resource/root_cause).
    assert out.related_incidents[0].service == "person-api"
    assert out.related_incidents[0].signature == "cache exhaustion"
    # excerpts only for incidents that carry a usable raw log — incident 2's
    # pruned log contributes the incident, never a fabricated excerpt.
    assert len(out.raw_log_excerpts) == 1
    assert "trace-abc" in out.raw_log_excerpts[0]
    # D13: span retrieval deferred — the note says so explicitly.
    assert "deferred" in out.note and "D13" in out.note


async def test_get_trace_context_evidence_unreachable_degrades(remote, deps, caplog):
    """v9 delta: an unreachable evidence endpoint degrades to "no excerpt" —
    the citation-matched incident is still returned, the failure is logged,
    and the tool call NEVER fails."""
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, citations=[{"trace_id": "trace-abc"}]),
                ow_incident(incident_id=2),
            ]
        ),
    )

    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/dashboard/incidents/1/raw-log/", dead)
    remote.route("GET", "/dashboard/incidents/2/raw-log/", dead)
    out = await get_trace_context(GetTraceContextIn(trace_id="trace-abc"), deps)
    assert len(out.related_incidents) == 1  # citation match survives
    assert out.raw_log_excerpts == []  # no fabricated excerpt
    assert "raw-log evidence fetch failed" in caplog.text


async def test_get_trace_context_no_match_is_empty_not_an_error(remote, deps):
    remote.route("GET", "/dashboard/data/", ow_payload([ow_incident()]))
    arm_evidence(remote, {1: None})
    out = await get_trace_context(GetTraceContextIn(trace_id="trace-none"), deps)
    assert out.related_incidents == []
    assert out.raw_log_excerpts == []


async def test_get_trace_context_openwindow_down_is_tool_error(remote, deps):
    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/dashboard/data/", dead)
    with pytest.raises(ToolError, match="get_trace_context failed"):
        await get_trace_context(GetTraceContextIn(trace_id="t"), deps)


# ---------------------------------------------------------------------------
# get_service_telemetry
# ---------------------------------------------------------------------------


async def test_get_service_telemetry_person_api(remote, ts, deps):
    remote.route("GET", "/api/v1/telemetry/pool", person_api_pool(reset_count=2))
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=5))
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(created_at=ts(-60)),  # recent
                ow_incident(created_at=ts(-120)),  # recent
                ow_incident(created_at=ts(-7200)),  # outside the 1h window
            ]
        ),
    )
    out = await get_service_telemetry(GetServiceTelemetryIn(service="person-api"), deps)
    assert out.service == "person-api"
    assert out.pool["reset_count"] == 2
    assert out.cache["flush_count"] == 5
    # recent_5xx proxy: incidents within the documented 1h window only.
    assert out.recent_5xx == 2


async def test_get_service_telemetry_unknown_service_is_tool_error(deps):
    with pytest.raises(ToolError, match="unsupported service"):
        await get_service_telemetry(GetServiceTelemetryIn(service="other-api"), deps)


async def test_get_service_telemetry_telemetry_down_is_tool_error(remote, deps):
    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/api/v1/telemetry/pool", dead)
    remote.route("GET", "/api/v1/telemetry/cache", dead)
    with pytest.raises(ToolError, match="get_service_telemetry failed"):
        await get_service_telemetry(GetServiceTelemetryIn(service="person-api"), deps)


async def test_get_service_telemetry_one_leg_down_awaits_both(remote, deps):
    """v9 m9: a one-leg failure under the old default gather ORPHANED the
    sibling request (still running, un-awaited; its exception surfaces as
    "never retrieved" noise). Both legs are awaited now: the dead pool leg
    fails the call with the pinned ToolError contract, and the cache leg's
    request still completes."""

    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/api/v1/telemetry/pool", dead)
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache())
    with pytest.raises(ToolError, match="get_service_telemetry failed"):
        await get_service_telemetry(GetServiceTelemetryIn(service="person-api"), deps)
    called = remote.paths_called()
    assert "GET /api/v1/telemetry/pool" in called
    assert "GET /api/v1/telemetry/cache" in called  # sibling awaited, not orphaned


# ---------------------------------------------------------------------------
# query_runbook
# ---------------------------------------------------------------------------


async def test_query_runbook_returns_the_page_wrapper(retriever, deps):
    chunk = RetrievedChunk(
        chunk_id="c" * 16,
        doc_id="cache-storm",
        section="Remediation",
        body_excerpt="flush the cache",
        score=0.8,
        source_kind="runbook",
    )
    retriever.chunks = [chunk]
    out = await query_runbook(QueryRunbookIn(query="cache storm", k=3), deps)
    assert out.chunks == [chunk]
    assert retriever.calls == [("cache storm", 3)]


async def test_query_runbook_default_k_is_five(retriever, deps):
    await query_runbook(QueryRunbookIn(query="q"), deps)
    assert retriever.calls == [("q", 5)]


async def test_query_runbook_empty_result_is_a_valid_page(retriever, deps):
    out = await query_runbook(QueryRunbookIn(query="nothing"), deps)
    assert out.chunks == []


# ---------------------------------------------------------------------------
# list_recent_incidents
# ---------------------------------------------------------------------------


async def test_list_recent_incidents_window_and_order(remote, ts, deps):
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, created_at=ts(-300), root_cause="old-ish"),
                ow_incident(incident_id=2, created_at=ts(-60), root_cause="fresh"),
                ow_incident(incident_id=3, created_at=ts(-99999), root_cause="stale"),
                ow_incident(incident_id=4, created_at="not-a-date", root_cause="corrupt"),
            ]
        ),
    )
    out = await list_recent_incidents(ListRecentIncidentsIn(window_seconds=3600), deps)
    # stale outside the window; corrupt ts unplaceable -> skipped, never guessed.
    assert [i.signature for i in out.incidents] == ["fresh", "old-ish"]
    # newest first.
    assert out.incidents[0].ts > out.incidents[1].ts


async def test_list_recent_incidents_fp_is_deterministic_and_salted(remote, ts, deps):
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, root_cause="rc", target_resource="person-api"),
                ow_incident(incident_id=2, root_cause="rc", target_resource="person-api"),
                ow_incident(incident_id=3, root_cause="rc", target_resource="other"),
            ]
        ),
    )
    out = await list_recent_incidents(ListRecentIncidentsIn(window_seconds=3600), deps)
    by_id = {i.signature: i for i in out.incidents}
    assert len(out.incidents) == 3
    fps = [i.fp for i in out.incidents]
    # Same stored identity fields -> same fp (deterministic grouping).
    assert fps[0] == fps[1]
    # Different service -> different fp.
    assert fps[2] != fps[0]
    # 16 hex chars, salted derivation (never conflated with canonical fp).
    assert len(fps[0]) == 16
    int(fps[0], 16)  # raises if not hex


async def test_incident_fp_delimiter_values_do_not_collide(remote, deps):
    """v9 m16: a delimiter character inside a field value can no longer
    collide fingerprints — ("svc|db", "boom") and ("svc", "db|boom") hashed
    to the SAME raw string under the old unescaped-join derivation."""
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, target_resource="svc|db", root_cause="boom"),
                ow_incident(incident_id=2, target_resource="svc", root_cause="db|boom"),
            ]
        ),
    )
    out = await list_recent_incidents(ListRecentIncidentsIn(window_seconds=3600), deps)
    assert len(out.incidents) == 2
    assert len({i.fp for i in out.incidents}) == 2  # distinct identities


async def test_list_recent_incidents_naive_timestamp_is_utc_not_a_crash(remote, deps):
    """v9 m5: a naive (offset-less) created_at is normalized to UTC by the
    single parser — placed in the window per the documented convention,
    never a TypeError against the aware cutoff that killed the whole call."""
    naive_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload([ow_incident(incident_id=1, created_at=naive_now)]),
    )
    out = await list_recent_incidents(ListRecentIncidentsIn(window_seconds=3600), deps)
    assert len(out.incidents) == 1  # placed, not skipped, not a crash