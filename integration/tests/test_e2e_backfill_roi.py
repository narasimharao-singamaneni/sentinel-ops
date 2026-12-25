"""E2E backfill ROI honesty (live, no mocks).

A reporter event timestamped six hours in the past — the backfill shape the
USER_GUIDE's scenario D demonstrates. A stamp-driven ROI would book the gap
between the event's timestamp and now as agent time (~21,600 s) and drive
``time_saved_minutes`` strongly negative (~-285 for this flavor). Sentinel
stamps ``received_at`` with the server clock at analyze entry and measures
agent time from there (v3 D1), so the honest ``agent_seconds`` is the
request's actual processing budget — bounded by the LLM/tool timeouts — and
the savings stay positive. The event rides a dedicated service (the
SEED_SERVICE pattern): the reference stack remediates person-api only, so a
whitelisted action here fails build_dry_run and the graph terminalizes inline
at manual_review — the roi write-back lands during the run, and the guard
identity stays disjoint from every other test's incidents in both directions.
"""

import uuid
from datetime import datetime, timedelta, timezone

import httpx

from e2e_helpers import (
    POOL_EXHAUSTION_DETAIL,
    ROI_V2_FIELDS,
    control_auth_headers,
    poll_incident_with_roi,
    synthetic_event,
)

# The event's own stamp: hours in the past, the backfill shape.
BACKFILL_AGE = timedelta(hours=6)

# A stamp-driven implementation would report agent_seconds >= the event's age
# (21,600 s) for this event. The honest measurement is the analyze request's
# own processing budget — one graph run bounded by SENTINEL_LLM_TIMEOUT_SECONDS
# (90 s in the harness) plus tool time. 600 s is generous for that budget and
# ~36x below the stamp-driven value: the assertion discriminates cleanly.
HONEST_AGENT_SECONDS_CEILING = 600.0

# Dedicated service (SEED_SERVICE pattern) — see the module docstring.
BACKFILL_SERVICE = "e2e-backfill-seed"


async def test_backfill_event_gets_honest_roi_not_stamp_driven(live_stack: dict):
    sentinel = live_stack["sentinel"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(
        base_url=sentinel, timeout=120.0, headers=control_auth_headers(live_stack["control_token"])
    ) as sent, httpx.AsyncClient(
        base_url=openwindow, timeout=30.0
    ) as ow:
        stale = (datetime.now(timezone.utc) - BACKFILL_AGE).isoformat()
        event = synthetic_event(
            f"/e2e-backfill-{uuid.uuid4().hex[:8]}",
            status_code=503,
            error_detail=POOL_EXHAUSTION_DETAIL,
            service=BACKFILL_SERVICE,
            timestamp=stale,
        )
        resp = await sent.post("/api/v1/analyze", json=event)
        assert resp.status_code == 200, f"analyze failed: {resp.status_code} {resp.text[:500]}"
        body = resp.json()
        incident_id = body.get("incident_id")
        assert incident_id, f"backfill analyze did not ingest an incident: {str(body)[:500]}"

        # The response carries roi on every path (terminal here: the dedicated
        # service terminalizes inline at manual_review). Its agent_seconds is
        # already the honest measurement — the stale stamp never enters it.
        resp_roi = body.get("roi")
        assert isinstance(resp_roi, dict) and resp_roi, (
            f"analyze response must carry roi: {str(body)[:500]}"
        )
        missing = ROI_V2_FIELDS - set(resp_roi)
        assert not missing, f"response roi is missing v2 fields: {sorted(missing)}"
        assert resp_roi["agent_seconds"] < HONEST_AGENT_SECONDS_CEILING, (
            f"response agent_seconds must be the measured processing budget "
            f"(< {HONEST_AGENT_SECONDS_CEILING}s), not the "
            f"{BACKFILL_AGE.total_seconds():.0f}s stamp gap: got {resp_roi['agent_seconds']!r}"
        )

        # The write-back lands on the incident's terminal path (the analyze
        # ran to completion synchronously — the poll confirms the row).
        incident = await poll_incident_with_roi(ow, str(incident_id))

    roi = incident["roi"]
    assert isinstance(roi, dict) and roi, f"incident must carry a valid roi object: {roi!r}"
    missing = ROI_V2_FIELDS - set(roi)
    assert not missing, f"roi is missing v2 fields: {sorted(missing)}"

    # v3 D1 — the measurement basis is received_at, never the event's stamp:
    # the honest agent time is the request's processing budget, bounded far
    # below the 6-hour stamp gap.
    assert 0 <= roi["agent_seconds"] < HONEST_AGENT_SECONDS_CEILING, (
        f"agent_seconds must be the measured processing budget "
        f"([0, {HONEST_AGENT_SECONDS_CEILING})s), not the "
        f"{BACKFILL_AGE.total_seconds():.0f}s stamp gap: got {roi['agent_seconds']!r}"
    )
    assert roi["tool_seconds"] >= 0
    assert roi["approval_wait_seconds"] >= 0
    assert roi["manual_base_minutes"] > 0, "the manual-triage base must be positive"

    # No stamp-driven negative savings: a stamp-driven implementation would
    # book ~360 agent-minutes against a 45-minute base and report roughly
    # -285; the honest measurement keeps the savings positive.
    saved = roi["time_saved_minutes"]
    assert isinstance(saved, (int, float)) and saved > 0, (
        f"time_saved_minutes must stay positive under the honest measurement "
        f"(a stamp-driven implementation would report ~-285 for a 6h-old "
        f"event), got {saved!r}"
    )
    # The stored roi always carries the pre-write-back status (finalize POSTs
    # the roi BEFORE flipping the flag — v2's honest record).
    assert roi["writeback_status"] == "not_attempted"