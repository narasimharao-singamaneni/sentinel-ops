"""E2E duplicate suppression (v2, live, no mocks).

Two identical error events pushed through analyze result in exactly ONE
openwindow incident. v2's analyze response carries no ``ingested``/
``duplicate`` flags (the envelope was replaced — its only consumer, the
reporter, never parsed the body), so suppression is asserted OUT-OF-BAND:
the openwindow incident count for that evidence, plus the second response's
``incident_id`` referencing the existing incident.

Determinism: both analyzes must see an EMPTY correlation window (the harness
runs CORRELATION_WINDOW_SECONDS=10), so the sleeps exceed the window before
the first analyze AND between the two. Identical prompt + the client's
greedy temperature-0 decoding -> byte-identical root_cause -> openwindow's
exact (root_cause, target_resource) 10-minute idempotency guard fires (the
DUPLICATE_IGNORED ride 201 with the existing id).

The count key is the GUARD'S OWN IDENTITY — (target_resource, root_cause) —
not a raw_log path marker, and the count is anchored to the rows THIS run
created (ids absent from the pre-POST snapshot). Identity alone is
window-dependent: a prior test's same-identity row either ABSORBS the first
POST (within openwindow's 10-minute guard window, views.py's cutoff — the
guard fired on ingest #1, not #2, same behavior under test) or is merely
HISTORY (older than the window — it cannot participate in dedup, and a slow
suite run leaves it behind as a second same-identity row). Counting raw
identity matches fails in the history case with two rows and one guard that
worked exactly as designed; counting new rows only is correct in both:
absorption -> zero new rows, creation -> exactly one, carrying this run's
evidence (unique path marker + 503 status).
"""

import asyncio
import uuid
from datetime import datetime, timezone

import httpx

from e2e_helpers import control_auth_headers, incident_raw_log

# The correlation window is 10s; sleep past it so neither analyze can see the
# other's events (and no earlier test's events) in its correlation history.
CORRELATION_SLEEP = 12.0


def _make_event(path: str) -> dict:
    return {
        "service": "person-api",
        "method": "GET",
        "path": path,
        "status_code": 503,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "request_id": uuid.uuid4().hex,
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "error_detail": "Too many concurrent requests. Please try again shortly.",
    }


async def test_identical_event_twice_yields_one_incident(live_stack: dict):
    sentinel = live_stack["sentinel"]
    openwindow = live_stack["openwindow"]
    path = f"/e2e-dedupe-{uuid.uuid4().hex[:8]}"
    event = _make_event(path)

    async with httpx.AsyncClient(
        base_url=sentinel, timeout=120.0, headers=control_auth_headers(live_stack["control_token"])
    ) as sent, httpx.AsyncClient(
        base_url=openwindow, timeout=10.0
    ) as ow:
        # Empty correlation window before the first analyze.
        await asyncio.sleep(CORRELATION_SLEEP)

        # Snapshot the pre-existing incident ids: if a prior test's incident
        # already shares this evidence's identity, openwindow's guard absorbs
        # the FIRST post — recognized below, never assumed away.
        before_ids = {str(i["id"]) for i in (await ow.get("/dashboard/data/")).json()["incidents"]}

        first = await sent.post("/api/v1/analyze", json=event)
        assert first.status_code == 200, first.text
        d1 = first.json()
        # The v1 envelope is REPLACED: no ingested/duplicate flags exist.
        assert "ingested" not in d1 and "duplicate" not in d1, (
            f"v2 analyze response must not carry dedupe flags: {sorted(d1)}"
        )
        assert d1["incident_id"], f"first analyze must reference an incident: {d1}"
        incident_id = str(d1["incident_id"])
        identity = d1["root_cause"]  # the guard's evidence-identity component

        # Empty correlation window between the two identical analyzes.
        await asyncio.sleep(CORRELATION_SLEEP)

        second = await sent.post("/api/v1/analyze", json=event)
        assert second.status_code == 200, second.text
        d2 = second.json()
        assert "ingested" not in d2 and "duplicate" not in d2, (
            f"v2 analyze response must not carry dedupe flags: {sorted(d2)}"
        )
        assert str(d2["incident_id"]) == incident_id, (
            "the second identical event must reference the EXISTING incident "
            f"(openwindow's guard fired): {d2['incident_id']} != {incident_id} | "
            f"root_cause #1: {identity[:300]!r} | root_cause #2: "
            f"{d2.get('root_cause', '<absent>')[:300]!r}"
        )

        # Out-of-band: exactly the rows this run created under the guard's
        # identity pair (see the module docstring) — a prior test's stale
        # same-identity row is history, not a double creation.
        data = (await ow.get("/dashboard/data/")).json()
        identity_rows = [
            inc
            for inc in data["incidents"]
            if inc.get("target_resource") == "person-api" and inc.get("root_cause") == identity
        ]
        assert any(str(inc["id"]) == incident_id for inc in identity_rows), (
            f"the referenced incident must exist under the guard identity: {identity_rows}"
        )
        new_rows = [inc for inc in identity_rows if str(inc["id"]) not in before_ids]
        if incident_id in before_ids:
            # A prior test's in-window incident absorbed this run's first post:
            # the guard fired on ingest #1 — zero new rows for this evidence.
            assert not new_rows, f"absorbed evidence must not create a row: {new_rows}"
        else:
            # This run's post created the incident: exactly one new row, and
            # its raw_log carries this run's evidence — the unique path
            # marker and the 503 status. (v8: raw_log left the poll wire —
            # fetched from the evidence endpoint, its sole wire path.)
            assert len(new_rows) == 1, (
                f"exactly one new incident for this evidence identity, "
                f"found {len(new_rows)}: {new_rows}"
            )
            raw = await incident_raw_log(ow, new_rows[0]["id"]) or ""
            assert path in raw, f"new incident must carry this run's path marker: {raw}"
            assert "status=503" in raw, f"new incident must carry the 503 status: {raw}"