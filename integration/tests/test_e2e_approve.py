"""E2E graph-level approve-to-execution loop (v2, live, no mocks).

The design's governed loop, end to end against real services: inject a real
fault -> analyze -> the approval becomes visible via GET /api/v1/approvals
(and openwindow's approval-queue proxy) -> approve via openwindow's decision
proxy (the sole decision surface) -> execution evidence from
GET /api/v1/executions and GET /api/v1/operations -> the incident shows
EXECUTED (written by the graph through the guarded status route, not by the
approve path). Citation validation is asserted against the LIVE RCA output:
every cited chunk id exists in the real index (read out-of-band from the
session's state file) and every quote matches the chunk body verbatim.
Re-deciding the same thread resolves to ALREADY_DECIDED (HTTP 200) with the
attempt count unchanged — a second decision can never land (D9).

The approval path is deterministic by configuration, not by mock: the harness
runs Sentinel at CONFIDENCE_AUTO_THRESHOLD=1.1, so every whitelisted action
pauses at APPROVAL_REQUIRED (the LLM's freedom to propose manual_review or
degrade to fallback is absorbed by force_approval's retry).
"""

import asyncio
import time
from datetime import datetime

import aiosqlite
import httpx

from e2e_helpers import (
    ALLOWED_ACTIONS,
    POLL_INTERVAL,
    ROI_V2_FIELDS,
    approve_via_proxy,
    control_auth_headers,
    expected_incident_fingerprint,
    force_approval,
)

# D8's per-action risk classes (policy.py's whitelist IS the risk map).
RISK_BY_ACTION = {"flush_cache": "low", "reset_pool": "high"}


async def _validate_chunk_citations(citations: list[dict], state_db: str) -> None:
    """The live RCA's citations, validated out-of-band against the real index:
    every chunk citation's ref exists in rag_chunks and its quote is a
    verbatim substring of the chunk body. Surviving chunk citations must also
    carry verified=True (D5 flipped them; a pre-verified or unflipped flag
    would mean the validation never ran). The LLM path's citations are ALL
    chunk citations (trace/log citations ride the fallback path only), so an
    empty chunk-citation set means the live RCA cited nothing at all — a
    degenerate output this test exists to catch."""
    chunk_citations = [c for c in citations if c.get("kind") == "chunk"]
    assert chunk_citations, f"live RCA cited no runbook chunks: {citations}"
    async with aiosqlite.connect(state_db) as db:
        for citation in chunk_citations:
            # One loop, one citation: the verified flag, the quote, and the DB
            # pairing all bind per iteration. Splitting them across two loops
            # lets a stale `quote` from the last iteration compare against
            # every earlier body — a false failure that looks like pipeline
            # corruption but is the check's own bug.
            assert citation.get("verified") is True, (
                f"chunk citation {citation.get('ref')!r} survived validation but "
                f"verified is not True: {citation}"
            )
            quote = citation.get("quote") or ""
            assert quote.strip(), f"chunk citation {citation.get('ref')!r} carries no quote"
            async with db.execute(
                "SELECT body FROM rag_chunks WHERE chunk_id = ?", (citation["ref"],)
            ) as cur:
                row = await cur.fetchone()
            assert row is not None, f"cited chunk {citation['ref']!r} is not in the live index"
            body = row[0]
            # Mirror the pipeline's contract EXACTLY (D5): validate_citations
            # strips the quote before the substring check — a whitespace-padded
            # verbatim quote is verbatim — so the out-of-band check asserts the
            # same thing. A stricter raw check would test the test, not the
            # pipeline (and would fail on quotes the validator legitimately
            # keeps). The failure message carries the evidence (repr of the
            # quote + body head) so any live-LLM citation misbehavior is
            # diagnosable from the assertion alone.
            assert quote.strip() in body, (
                f"quote of chunk {citation['ref']!r} is not a substring of the "
                f"indexed body even after strip; quote={quote[:300]!r} "
                f"body_head={body[:300]!r}"
            )


async def _poll_executed_incident(ow: httpx.AsyncClient, incident_id: str, budget: float = 60.0) -> dict:
    """Poll the dashboard until the incident is EXECUTED with its final roi.

    The decision proxy's EXECUTED answer means the resume completed; the
    graph's status flip and roi write-back are polled defensively against
    any async ordering."""
    deadline = time.monotonic() + budget
    last: dict | None = None
    while time.monotonic() < deadline:
        data = (await ow.get("/dashboard/data/")).json()
        last = next((i for i in data["incidents"] if str(i["id"]) == str(incident_id)), None)
        if last and last["status"] == "EXECUTED" and last.get("roi"):
            return last
        await asyncio.sleep(POLL_INTERVAL)
    raise AssertionError(f"incident {incident_id} never reached EXECUTED+roi: {str(last)[:500]}")


async def test_approve_loop_executes_end_to_end(live_stack: dict):
    sentinel = live_stack["sentinel"]
    openwindow = live_stack["openwindow"]
    state_db = live_stack["state_db"]

    async with httpx.AsyncClient(
        base_url=sentinel, timeout=120.0, headers=control_auth_headers(live_stack["control_token"])
    ) as sent, httpx.AsyncClient(
        base_url=openwindow, timeout=30.0
    ) as ow:
        # --- inject + analyze until the approval path engages -------------
        body, event = await force_approval(sent)
        thread_id = body["analysis_id"]
        assert thread_id.startswith("incident-"), thread_id

        # Paused response contract: the only mode that interrupts.
        assert body["policy_mode"] == "APPROVAL_REQUIRED"
        assert body["fallback"] is False, "a paused analysis is never the fallback RCA"
        assert body["approval"] is not None and body["approval"]["required"] is True
        assert body["approval"]["expires_at"], "paused approval must carry its expiry"
        assert body["execution"] is None, "a paused analysis never executed"
        assert body["roi"], "paused response carries the provisional roi"
        assert body["recommended_action"] in ALLOWED_ACTIONS - {"manual_review"}, (
            f"APPROVAL_REQUIRED implies a whitelisted action: {body['recommended_action']}"
        )
        assert body["dry_run"] is not None and body["dry_run"]["action"] == body["recommended_action"]
        incident_id = body["incident_id"]
        assert incident_id, f"paused analyze must have ingested the incident: {body}"
        fingerprint = expected_incident_fingerprint(
            event["service"], event["error_detail"], event["path"]
        )

        # Citation validation against the live RCA output (D5, out-of-band).
        await _validate_chunk_citations(body["citations"], state_db)

        # --- the approval is visible on BOTH surfaces ----------------------
        approvals = (await sent.get("/api/v1/approvals")).json()["approvals"]
        item = next((a for a in approvals if a["thread_id"] == thread_id), None)
        assert item is not None, f"approval for {thread_id} not in Sentinel's queue"
        assert item["status"] == "PENDING"
        assert item["action"] == body["recommended_action"]
        assert item["service"] == "person-api"
        assert item["risk_class"] == RISK_BY_ACTION[item["action"]]
        assert item["rca_summary"].startswith(body["root_cause"])
        assert item["citations"], "approval item must carry the RCA's citations"
        assert item["dry_run"]["action"] == item["action"]
        # The interrupt payload's expires_at is read FROM THE ROW, so the
        # response and the queue item carry the same stored value.
        assert datetime.fromisoformat(item["expires_at"]) == datetime.fromisoformat(
            body["approval"]["expires_at"]
        )

        queue = (await ow.get("/dashboard/approvals/")).json()
        proxied = next((a for a in queue["items"] if a["thread_id"] == thread_id), None)
        assert proxied is not None, "approval not visible via openwindow's queue proxy"
        assert proxied["action"] == item["action"]

        # --- approve through the proxy (the sole decision surface) ---------
        decision = await approve_via_proxy(ow, thread_id)
        assert decision.status_code == 200, decision.text
        outcome = decision.json()
        assert outcome == {
            "ok": True,
            "status": "EXECUTED",
            "message": "Executed.",
        }, f"unexpected decision outcome: {outcome}"

        # --- execution evidence: the attempt + the operation record --------
        executions = (await sent.get("/api/v1/executions")).json()["executions"]
        recorded = [e for e in executions if e["thread_id"] == thread_id]
        assert len(recorded) == 1, f"exactly one execution record expected, got {recorded}"
        attempt = recorded[0]
        assert attempt["incident_id"] == fingerprint, (
            f"execution keys on the incident fingerprint: {attempt['incident_id']} != {fingerprint}"
        )
        assert attempt["status"] == "SUCCEEDED"
        assert attempt["mode"] == "approved"
        assert attempt["dry_run"] is False, "v2 executes for real — dry_run is always False"
        assert attempt["action"] == body["recommended_action"]
        assert attempt["target"] == "person-api"
        assert attempt["attempt_no"] == 1
        assert attempt["timestamp"]
        assert attempt["operation_id"]

        operations = (await sent.get("/api/v1/operations")).json()["operations"]
        op = next((o for o in operations if o["thread_id"] == thread_id), None)
        assert op is not None, f"operation for {thread_id} not in Sentinel's records"
        assert op["status"] == "SUCCEEDED"
        assert op["attempt_count"] == 1
        assert op["mode"] == "approval"
        assert op["incident_fp"] == fingerprint
        assert op["approval_ref"] == thread_id
        assert op["action"] == body["recommended_action"]
        assert op["risk_class"] == RISK_BY_ACTION[op["action"]]
        assert op["operation_id"] == attempt["operation_id"]

        # --- the incident is EXECUTED with the v2 roi (graph-written) -------
        incident = await _poll_executed_incident(ow, incident_id)
        assert incident["root_cause"] == body["root_cause"]
        assert incident["target_resource"] == "person-api"
        roi = incident["roi"]
        missing = ROI_V2_FIELDS - set(roi)
        assert not missing, f"roi is missing v2 fields: {sorted(missing)}"
        assert roi["manual_base_minutes"] > 0
        assert roi["approval_wait_seconds"] >= 0
        assert isinstance(roi["time_saved_minutes"], (int, float)) and roi["time_saved_minutes"] > 0
        # The stored roi always carries the pre-write-back status (finalize
        # POSTs the roi BEFORE flipping the flag — v2's honest record).
        assert roi["writeback_status"] == "not_attempted"

        # --- re-deciding the same thread can never land (D9) ---------------
        again = await approve_via_proxy(ow, thread_id)
        assert again.status_code == 200, f"re-decision must ride 200: {again.text}"
        replay = again.json()
        assert replay["ok"] is False
        assert replay["status"] == "ALREADY_DECIDED", replay

        operations = (await sent.get("/api/v1/operations")).json()["operations"]
        op = next((o for o in operations if o["thread_id"] == thread_id), None)
        assert op is not None and op["attempt_count"] == 1, (
            f"a second decision must not invoke the handler again: {op}"
        )
        executions = (await sent.get("/api/v1/executions")).json()["executions"]
        recorded = [e for e in executions if e["thread_id"] == thread_id]
        assert len(recorded) == 1, "re-decision must not double-execute"