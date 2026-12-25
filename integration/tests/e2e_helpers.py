"""Shared helpers for the no-mock live E2E tests (v2).

Everything here is real: real HTTP against the live stack, real log lines from
the person-api structured logger, real PostgreSQL-backed dashboard data, real
LLM output. The v2 contracts these helpers encode:

- analyze responses carry NO ``ingested``/``duplicate`` flags — duplicate
  suppression is asserted out-of-band (openwindow incident counts).
- decisions are thread-keyed (``analysis_id`` = thread_id) and ride openwindow's
  decision proxy (the sole decision surface).
- the harness runs Sentinel at CONFIDENCE_AUTO_THRESHOLD=1.1, so whitelisted
  actions deterministically pause at APPROVAL_REQUIRED; the retry helpers here
  absorb the LLM's freedom to propose manual_review or degrade to fallback.
"""

import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

FALLBACK_ROOT_CAUSE = "llm_unavailable"
ALLOWED_ACTIONS = {"flush_cache", "reset_pool", "manual_review"}
POLL_BUDGET = 60.0
POLL_INTERVAL = 2.0

# RoiReport's full v2 field set — a write-back missing any of these is a
# contract break. (v1's runbook_class/breakdown/manual_estimate_minutes/
# tool_time_minutes are GONE; the dashboard's roi partial still renders
# them, degrading to "unknown"/empty/"unavailable" — template mismatch
# flagged in tasks.md 6.1's note.)
ROI_V2_FIELDS = {
    "manual_base_minutes",
    "agent_seconds",
    "tool_seconds",
    "approval_wait_seconds",
    "distinct_error_signatures",
    "distinct_services",
    "time_saved_minutes",
    "adjustment_factors",
    "writeback_status",
}

# The approval-forcing retry budget: every attempt is a full graph run with a
# real LLM call. Threshold 1.1 makes whitelisted actions deterministically
# APPROVAL_REQUIRED, but the LLM is free to propose manual_review (gate rows
# 1/3) and the graph can degrade to the fallback RCA — those attempts produce
# no approval row, so retry with a fresh body within this budget.
APPROVAL_BUDGET = 300.0
APPROVAL_ATTEMPT_SPACING = 1.0

# Evidence flavors: pool exhaustion (503) and DB timeout (504) — the two real
# faults the person-api reporter emits.
POOL_EXHAUSTION_DETAIL = "Too many concurrent requests. Please try again shortly."
DB_TIMEOUT_DETAIL = "database query timeout after 1.0s (pg_sleep 5.0s exceeded DB_QUERY_TIMEOUT)"

# The dashboard seed's dedicated service name. openwindow's ingest guard is an
# exact (root_cause, target_resource) pair over a 10-minute window, and the
# live LLM reliably collapses the 504/DB_TIMEOUT evidence flavor onto the SAME
# root_cause ('...' — a literal ellipsis it produces under greedy decoding).
# A person-api seed therefore ABSORBS the real db_timeout test's incident (the
# guard answers 201 with the EXISTING id; the real event's raw_log/trace never
# get a row and its poll can never match). The seed only needs a terminal
# roi-bearing incident to render — never the person-api namespace — so it runs
# under its own service: its guard identity can no longer collide with ANY
# fault test's, in either direction. The reference stack remediates
# person-api only, so a whitelisted action on this service fails build_dry_run
# and the seed deterministically terminalizes inline at manual_review (the
# APPROVAL_REQUIRED branch in seed_terminal_incident stays as a defense).
SEED_SERVICE = "e2e-dashboard-seed"


def traces_for_request_ids(log_dir: Path, request_ids: list[str]) -> dict[str, str]:
    """Map request ids to real OTel trace ids via person-api structured log lines."""
    wanted = set(request_ids)
    files = sorted(log_dir.glob("person-api-*.log"))
    assert files, f"no person-api log file under {log_dir}"
    deadline = time.monotonic() + 10.0
    found: dict[str, str] = {}
    while len(found) < len(wanted) and time.monotonic() < deadline:
        found = {}
        for path in files:
            with open(path, "r", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rid = entry.get("request_id")
                    if rid in wanted and entry.get("trace_id"):
                        found[rid] = entry["trace_id"]
        if len(found) < len(wanted):
            time.sleep(0.5)
    missing = wanted - set(found)
    assert not missing, f"no structured log line with a trace_id for request ids: {sorted(missing)[:3]}"
    return found


def raw_trace(raw_log: str | None) -> str | None:
    match = re.search(r"trace_id=([0-9a-f]{32})", raw_log or "")
    return match.group(1) if match else None


async def incident_raw_log(ow: httpx.AsyncClient, incident_id) -> str | None:
    """v8 (M9 trim): raw_log left the /dashboard/data/ poll wire — this
    fetches one incident's raw log from the per-incident evidence endpoint,
    its sole wire path after ingest. A pruned or never-present log rides as
    None (the endpoint's honest empty state)."""
    resp = await ow.get(f"/dashboard/incidents/{incident_id}/raw-log/")
    assert resp.status_code == 200, (
        f"evidence endpoint failed for incident {incident_id}: "
        f"{resp.status_code} {resp.text[:200]}"
    )
    return resp.json().get("raw_log")


async def incidents_matching(
    ow: httpx.AsyncClient, incidents: list[dict], target_resource: str, raw_marker: str
) -> list[dict]:
    """Light-poll candidates for this evidence, matched on target + raw marker.

    v8 (M9 trim): the poll rows no longer carry raw_log, so the marker check
    fetches each target-matching candidate's raw log through the evidence
    endpoint. Matched rows come back with ``raw_log`` ATTACHED, so callers
    read evidence exactly as they did before the wire split.
    """
    matched = []
    for inc in incidents:
        if inc.get("target_resource") != target_resource:
            continue
        raw = await incident_raw_log(ow, inc["id"])
        if raw_marker in (raw or ""):
            matched.append({**inc, "raw_log": raw})
    return matched


def synthetic_event(
    path: str,
    status_code: int = 503,
    error_detail: str = POOL_EXHAUSTION_DETAIL,
    service: str = "person-api",
    timestamp: str | None = None,
) -> dict:
    """A reporter-shape analyze body (AnalyzeRequest's exact field set) with
    fresh uuids — every call is a new incident instance. ``timestamp``
    overrides the event's own stamp (fresh by default); the backfill test
    uses it to send a stale stamp and prove the ROI ignores it."""
    return {
        "service": service,
        "method": "GET",
        "path": path,
        "status_code": status_code,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "request_id": uuid.uuid4().hex,
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "error_detail": error_detail,
    }


def expected_incident_fingerprint(service: str, error_detail: str, endpoint: str | None) -> str:
    """``_derive_incident``'s fingerprint, computed by the test itself:
    sha256(f"{service}|{signature}|{endpoint or ''}")[:16], where signature is
    the error_detail text before the first ':' (else the whole detail;
    empty/blank -> "unknown"). The executions/operations rows key on it."""
    detail = error_detail or ""
    if ":" in detail:
        signature = detail.split(":", 1)[0].strip() or "unknown"
    else:
        signature = detail.strip() or "unknown"
    return hashlib.sha256(f"{service}|{signature}|{endpoint or ''}".encode()).hexdigest()[:16]


async def force_approval(
    sent: httpx.AsyncClient,
    path: str | None = None,
    error_detail: str = POOL_EXHAUSTION_DETAIL,
    budget: float = APPROVAL_BUDGET,
) -> tuple[dict, dict]:
    """POST fresh reporter-shape events until analyze pauses at
    APPROVAL_REQUIRED. Returns (paused analyze body, the event that paused it).

    Threshold 1.1 makes every whitelisted action APPROVAL_REQUIRED, but an
    attempt can land on MANUAL_REVIEW (the LLM proposed manual_review, or the
    graph degraded to the fallback RCA) — those produce no approval row, so
    retry with a fresh body (new uuids, same evidence flavor) within budget.
    The path is stable across attempts: same service|signature|endpoint ->
    same fingerprint -> openwindow's 10-minute dedupe keeps the incident id
    stable, so retries never fork the tracker.

    sentinel-ops-v9 (m33): a non-200 analyze response (one real-LLM graph run
    lost to a transient 5xx) is a retryable attempt WITHIN the budget, never
    an immediate test failure — the old per-attempt assert let one transient
    loss fail the test despite the remaining budget. Tolerated failures are
    logged with their status and counted; the count rides the exhaustion
    failure, so tolerance never masks a genuinely stuck policy path.
    """
    path = path or f"/e2e-approve-{uuid.uuid4().hex[:8]}"
    deadline = time.monotonic() + budget
    last: dict | None = None
    transient_failures = 0
    while time.monotonic() < deadline:
        event = synthetic_event(path, status_code=503, error_detail=error_detail)
        resp = await sent.post("/api/v1/analyze", json=event)
        if resp.status_code != 200:
            transient_failures += 1
            print(
                f"[e2e] analyze attempt answered {resp.status_code} "
                f"(tolerated transient failure #{transient_failures}, "
                f"retrying within budget): {resp.text[:200]}",
                flush=True,
            )
            await asyncio.sleep(APPROVAL_ATTEMPT_SPACING)
            continue
        body = resp.json()
        if body["policy_mode"] == "APPROVAL_REQUIRED":
            return body, event
        last = body
        await asyncio.sleep(APPROVAL_ATTEMPT_SPACING)
    raise AssertionError(
        f"no APPROVAL_REQUIRED analyze within {budget}s "
        f"(tolerated {transient_failures} transient non-200 attempts; last attempt: "
        f"policy_mode={last.get('policy_mode') if last else '<none>'}, "
        f"root_cause={(last.get('root_cause') or '')[:120] if last else '<none>'})"
    )


async def approve_via_proxy(ow: httpx.AsyncClient, thread_id: str, approved: bool = True) -> httpx.Response:
    """Decide a thread through openwindow's decision proxy — the sole decision
    surface (the browser stays same-origin; the proxy posts Sentinel's v2
    execute body server-side). Always answers 200 JSON {ok, status, message}
    for valid bodies.

    v4: the proxy is CSRF-protected — the browser's only guard. The handshake
    is real, not simulated: fetch the dashboard once so Django sets the
    csrftoken cookie (httpx persists it on this client), then present the
    cookie value as X-CSRFToken. Without the cookie the proxy answers 403 and
    nothing reaches Sentinel.
    """
    if not ow.cookies.get("csrftoken"):
        page = await ow.get("/dashboard/")
        assert page.status_code == 200, (
            f"dashboard fetch failed: {page.status_code} {page.text[:200]}"
        )
    csrf = ow.cookies.get("csrftoken")
    assert csrf, "the dashboard did not seed a csrftoken cookie"
    return await ow.post(
        f"/dashboard/approvals/{thread_id}/decision/",
        json={"approved": approved, "approved_by": "e2e-live", "note": "live e2e decision"},
        headers={"X-CSRFToken": csrf},
    )


def control_auth_headers(control_token: str) -> dict[str, str]:
    """v4 D1 — the Bearer header direct callers of Sentinel's gated mutators
    must present. Rides as a CLIENT DEFAULT so every POST on that client
    carries it (per-request headers would have to repeat it at each call
    site). Read-only GETs never consult the token; the header is inert there.
    """
    return {"Authorization": f"Bearer {control_token}"}


async def find_approval_for_incident(sent: httpx.AsyncClient, root_cause: str) -> dict:
    """The PENDING approval item whose rca_summary starts with the incident's
    root_cause (Sentinel composes rca_summary as f"{root_cause} —
    {reasoning[:200]}"). Newest wins — the queue lists created_at ASC. Used
    when the event came from person-api's reporter (no analyze body in hand).
    """
    resp = await sent.get("/api/v1/approvals")
    assert resp.status_code == 200, resp.text
    items = resp.json()["approvals"]
    matches = [
        item
        for item in items
        if item.get("status") == "PENDING"
        and (item.get("rca_summary") or "").startswith(root_cause)
    ]
    assert matches, (
        f"no PENDING approval whose rca_summary starts with {root_cause[:80]!r}; "
        f"queue holds {len(items)} item(s)"
    )
    return matches[-1]


async def poll_incident_with_roi(ow: httpx.AsyncClient, incident_id: str, budget: float = POLL_BUDGET) -> dict:
    """Poll /dashboard/data/ until the incident row exists with an roi object.

    roi is finalize-only: a paused (APPROVAL_REQUIRED) incident carries roi
    null until its decision resumes the graph; a terminal analyze has already
    written it back. The poll is the terminal-path signal, whatever the route.
    """
    deadline = time.monotonic() + budget
    last: dict | None = None
    while time.monotonic() < deadline:
        data = (await ow.get("/dashboard/data/")).json()
        last = next((i for i in data["incidents"] if str(i["id"]) == str(incident_id)), None)
        if last and last.get("roi"):
            return last
        await asyncio.sleep(POLL_INTERVAL)
    raise AssertionError(
        f"incident {incident_id} never reached a terminal roi within {budget}s "
        f"(last seen: {json.dumps(last)[:500] if last else '<absent>'})"
    )


async def seed_terminal_incident(sent: httpx.AsyncClient, ow: httpx.AsyncClient, path: str | None = None) -> dict:
    """Drive one fresh event to a terminal path — finalize has written the roi
    — and return the openwindow incident row.

    The event rides SEED_SERVICE, not person-api: openwindow's (root_cause,
    target_resource) guard would otherwise absorb the real db_timeout test's
    incident into this seed (the live LLM collapses both 504 flavors onto the
    same root_cause), and the db_timeout poll could never see its own row.
    Under SEED_SERVICE the guard identity is disjoint from every fault test's.

    Terminalization: the reference stack remediates person-api only, so a
    whitelisted action here fails build_dry_run and forces manual_review —
    the seed terminalizes inline and the roi write-back lands during the run.
    The APPROVAL_REQUIRED branch below is therefore unreachable in practice;
    it stays as a defense should the graph's service posture ever change.
    MANUAL_REVIEW and the fallback terminalize inline too — either way the
    incident ends roi-bearing, so a single analyze always suffices — no retry
    loop needed here.
    """
    event = synthetic_event(
        path or f"/e2e-dashboard-{uuid.uuid4().hex[:8]}",
        status_code=504,
        error_detail=DB_TIMEOUT_DETAIL,
        service=SEED_SERVICE,
    )
    resp = await sent.post("/api/v1/analyze", json=event)
    assert resp.status_code == 200, f"analyze failed: {resp.status_code} {resp.text[:500]}"
    body = resp.json()
    incident_id = body.get("incident_id")
    assert incident_id, f"analyze did not ingest an incident: {json.dumps(body)[:500]}"
    if body["policy_mode"] == "APPROVAL_REQUIRED":
        decision = await approve_via_proxy(ow, body["analysis_id"])
        assert decision.status_code == 200, f"decision proxy failed: {decision.text[:500]}"
    return await poll_incident_with_roi(ow, incident_id)