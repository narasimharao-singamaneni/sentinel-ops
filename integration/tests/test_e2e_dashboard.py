"""E2E dashboard live render.

+v: a seeded real-LLM incident renders on the live GET /dashboard/ HTML with
its root-cause text, its incident row, and its roi lifecycle story. v2 roi
note: the roi partial still renders v1 field names — runbook_class,
breakdown and tool_time_minutes are absent from v2's RoiReport, so those
lines degrade to "unknown"/empty/"unavailable" (template mismatch flagged in
tasks.md 6.1's note). approval-expiry-settlement note: the seed terminalizes
as MANUAL_REVIEW (SEED_SERVICE fails build_dry_run), so the card renders the
outcome line INSTEAD of a time-saved headline — the savings value appears
nowhere on the page.
-v: the dashboard on an empty database renders 200 with zeroed counts (never
a 500). The empty-state assertions engage whenever the live session's database
is actually empty (always true when this file is run as its documented
verification command, on a fresh per-session database).
"""

import html

import httpx

from e2e_helpers import control_auth_headers, seed_terminal_incident


async def test_dashboard_renders_without_500(live_stack: dict):
    """The dashboard must never 500. When the session database is actually
    empty (true when this file runs on its own, on a fresh per-session DB) the
    zeroed empty state must render — that is the "no 500 on empty DB" guarantee.
    """
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        page = await ow.get("/dashboard/")
        assert page.status_code == 200, f"dashboard must never 500: {page.status_code}"
        data = (await ow.get("/dashboard/data/")).json()
        counts = data["counts"]

        if counts["total"] == 0:
            assert 'id="chip-total">0<' in page.text, "total chip must render zeroed"
            assert 'id="chip-new">0<' in page.text
            assert 'id="chip-executed">0<' in page.text
            assert "No incidents found" in page.text, "empty state must be visible"
            assert 'id="chip-saved">0.0 min' in page.text
            assert data["totals"]["time_saved_minutes"] == 0.0


async def test_dashboard_live_render_contains_incident_and_roi(live_stack: dict):
    sentinel = live_stack["sentinel"]
    openwindow = live_stack["openwindow"]

    async with httpx.AsyncClient(
        base_url=sentinel, timeout=120.0, headers=control_auth_headers(live_stack["control_token"])
    ) as sent, httpx.AsyncClient(
        base_url=openwindow, timeout=10.0
    ) as ow:
        # The seed drives the incident to a TERMINAL path: v2's roi is
        # finalize-only, so a paused (APPROVAL_REQUIRED) incident carries
        # roi null until its decision resumes the graph — and the roi card
        # needs it.
        incident = await seed_terminal_incident(sent, ow)
        roi = incident["roi"]

        page = await ow.get("/dashboard/")

    assert page.status_code == 200
    body = page.text
    assert html.escape(incident["root_cause"]) in body, "live HTML must contain the incident's root cause"
    assert incident["target_resource"] in body
    # approval-expiry-settlement: the seed terminalizes as MANUAL_REVIEW (the
    # docstring of seed_terminal_incident says so), so the card tells the
    # lifecycle story — the outcome line REPLACES the savings headline and
    # the saved minutes appear nowhere (the pre-change contract rendered
    # time_saved_minutes through the mins2 filter here).
    assert roi.get("outcome") == "manual_review", f"seed must terminalize manual_review: {roi}"
    assert "manual review \u2014 not executed" in body, "the outcome line must render on the card"
    assert (
        f"{float(roi['time_saved_minutes']):.2f} min" not in body
    ), "a non-executed outcome suppresses the savings figure"
    assert (
        f'class="incident-row" data-id="{incident["id"]}" data-status="{incident["status"]}"' in body
    ), "live HTML must render the incident row"