"""The five graph nodes (design D3 topology; node bodies D2-D10).

Every node reads a TYPED :class:`GraphState` (langgraph validates channel
values against the schema on the way in) and returns ``model_dump(mode=
"json")`` dicts — the strict-msgpack saver (``allowed_msgpack_modules=
None``) blocks Pydantic instances in channel values, so the boundary dumps
and the read side revalidates (D4 rule 5; probe-verified, behavioral test
in test_graph pins the degradation).

Deps arrive by construction (D12): ``build_graph_nodes`` closes over the
store connection, the LLM protocol, the retriever, the in-process MCP
client, Settings, and the HTTP client — nothing patches internals.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import aiosqlite
import httpx
from langgraph.types import interrupt
from mcp.client.client import Client

from ..config import Settings
from ..graph.state import (
    ApprovalDecision,
    ApprovalInterruptPayload,
    Citation,
    Correlation,
    DryRunPayload,
    ExecutionRecord,
    GraphState,
    LLMRCAOutput,
    PolicyDecision,
    RCAResult,
)
from ..llm.client import LLMUnavailable, Message, StructuredLLM
from ..policy import decide_policy
from ..rag.index import validate_citations
from ..roi import compute_roi, write_back_roi
from ..store.approvals import (
    get_approval,
    insert_approval_if_absent,
    set_approval_incident_id,
)
from ..store.db import parse_utc
from ..store.operations import (
    get_operation_by_thread,
    insert_operation_if_absent,
    transition_operation,
)
from ..tools.models import ExecuteToolResult, RecentIncidents
from ..tools.registry import Retriever

log = logging.getLogger("aiops_sentinel.graph")

NodeFn = Callable[[GraphState], Awaitable[dict[str, Any]]]


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _ttl_text(minutes: int) -> str:
    """``now + minutes`` in the store's single timestamp format
    (store/db.py owns the format — one writer pattern, one parser)."""
    moment = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _result_error_text(result: Any) -> str:
    """Human-readable detail from an ``is_error`` tool result. The content
    blocks are the only detail available: ``structured_content`` is None
    on error results (probe-verified) — never model_validate it."""
    parts = [
        block.text for block in (result.content or []) if getattr(block, "text", None)
    ]
    return "; ".join(parts) if parts else "(tool returned no detail)"


def _trace_citations(state: GraphState) -> list[Citation]:
    """Server-side trace references for the fallback RCA (design:
    ``evidence_citations=trace_citations(state)``) — v1's shape: the
    trace/request ids the SERVER knows, never model-invented. Trace/log
    citations pass citation validation unchanged (D5: they never verify
    and never halve)."""
    citations: list[Citation] = []
    if state.incident.trace_id:
        citations.append(Citation(kind="trace", ref=state.incident.trace_id))
    if state.incident.request_id:
        citations.append(Citation(kind="log", ref=state.incident.request_id))
    return citations


def _signature_variants(signature: str) -> list[str]:
    """snake_case<->CamelCase variants of the error signature as query
    terms (design D5: cheap recall boost under the OR-join — AND would
    silently empty the result set on uneven corpus coverage)."""
    tokens = [t for t in re.split(r"[^A-Za-z0-9_]+", signature) if t]
    if not tokens:
        return []
    snake = "_".join(t.lower() for t in tokens)
    camel = tokens[0].lower() + "".join(
        t[:1].upper() + t[1:].lower() for t in tokens[1:]
    )
    return [v for v in (snake, camel) if v and v != signature]


# System prompt: schema contract + whitelist + action-choice guidance +
# citation rule (design prompt-assembly section). No model name appears in
# the prompt (D1). The action-choice guidance is generic on purpose — it
# tells the model to FOLLOW runbook-corroborated evidence, never which
# evidence maps to which action (the runbooks carry that), and the policy
# gate stays the sole enforcer: it re-checks the whitelist regardless.
_SYSTEM_PROMPT = (
    "You are the root-cause-analysis engine of a local AI-ops reference "
    "stack. Analyze the incident and answer with a single JSON object that "
    "matches the provided schema exactly.\n"
    "\n"
    "Remediation whitelist — dry_run_action must be one of: flush_cache, "
    "reset_pool, manual_review. Choose manual_review whenever the evidence "
    "does not support a whitelisted action; never propose anything else. "
    "When retrieved chunks corroborate a whitelisted action — the "
    "incident's symptoms match a runbook's documented symptoms and that "
    "runbook prescribes the action — propose that action rather than "
    "deferring to manual_review. Conflicting or insufficient evidence "
    "(e.g., a different failure mode implied by status codes or timeouts) "
    "outranks a runbook match; in that case manual_review remains correct."
    "\n"
    "\n"
    "Citation rule: cite chunk ids from the provided context only; never "
    "invent ids. Every chunk citation must quote the chunk body verbatim."
)


def _build_messages(state: GraphState) -> list[Message]:
    """Prompt assembly (design, determinism-preserving): incident JSON,
    correlation summary, retrieved chunks as nameable
    ``[{chunk_id, doc_id, section, body_excerpt}]`` so citations are
    nameable. ``raw_log`` rides inside the incident JSON — already capped
    at 8KB by the state schema, so the prompt never embeds more."""
    chunks = [
        {
            "chunk_id": c.chunk_id,
            "doc_id": c.doc_id,
            "section": c.section,
            "body_excerpt": c.body_excerpt,
        }
        for c in state.retrieved_chunks
    ]
    user_payload = {
        "incident": state.incident.model_dump(mode="json"),
        "correlation": (
            state.correlation.model_dump(mode="json") if state.correlation else None
        ),
        "retrieved_chunks": chunks,
    }
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload)},
    ]


# ---------------------------------------------------------------------------
# The node factory
# ---------------------------------------------------------------------------


def build_graph_nodes(
    *,
    db: aiosqlite.Connection,
    llm: StructuredLLM,
    retriever: Retriever,
    client: Client,
    settings: Settings,
    http: httpx.AsyncClient,
) -> dict[str, NodeFn]:
    """Close every dep into the five node bodies; the dict keys are the
    graph's node names (workflow.py wires them)."""

    # ------------------------------------------------------------------
    # 1. correlate_and_retrieve (D3: fingerprint+window grouping, FTS5
    #    retrieval, REAL distinct counters — the M9 fix).
    # ------------------------------------------------------------------

    async def correlate_and_retrieve(state: GraphState) -> dict[str, Any]:
        degraded = state.degraded

        # (1) recent openwindow incidents via the in-process tool (D6's
        # single invocation path). Fetch failure degrades to empty history
        # — the analysis never fails because the tracker is down (same
        # posture as the ingest below). raise_exceptions=True surfaces
        # unmapped handler faults raw, so both the is_error result AND a
        # raised exception land here.
        history: list[Any] = []
        try:
            res = await client.call_tool(
                "list_recent_incidents",
                {"window_seconds": settings.CORRELATION_WINDOW_SECONDS},
            )
            if res.is_error:
                log.warning(
                    "correlate: list_recent_incidents failed (%s) — empty "
                    "history, degraded",
                    _result_error_text(res),
                )
                degraded = True
            else:
                history = RecentIncidents.model_validate(res.structured_content).incidents
        except Exception as exc:  # noqa: BLE001 — never crash the graph here
            log.warning(
                "correlate: incident history unavailable (%r) — empty "
                "history, degraded",
                exc,
            )
            degraded = True

        # (2) group by fingerprint within the window; REAL distinct
        # counters. The current incident counts in the counters (it IS an
        # event in the window — the ROI formula's max(0, n-1) baseline is
        # one incident); its canonical fingerprint never matches
        # openwindow's salted derivation (handlers._incident_fp), so
        # grouping runs over history only. related_incident_fps = the
        # fingerprints that RECURRED in the window (>=2 incidents sharing
        # an fp) — a one-off historical incident is context, not a
        # relative.
        groups: dict[str, list[Any]] = {}
        for inc in history:
            groups.setdefault(inc.fp, []).append(inc)
        correlation = Correlation(
            window_events=len(history) + 1,
            distinct_error_signatures=len(
                {state.incident.error_signature} | {i.signature for i in history}
            ),
            distinct_services=len(
                {state.incident.service} | {i.service for i in history}
            ),
            related_incident_fps=sorted(
                fp for fp, members in groups.items() if len(members) >= 2
            ),
        )

        # (3) FTS5 retrieval. The query is a RAW string — Fts5Retriever
        # sanitizes internally (D5: raw text NEVER reaches MATCH). Terms:
        # the error signature + its case variants + service + endpoint
        # (the design's "symptom terms" composed from state).
        terms = [state.incident.error_signature, *_signature_variants(state.incident.error_signature)]
        if state.incident.service:
            terms.append(state.incident.service)
        if state.incident.endpoint:
            terms.append(state.incident.endpoint)
        chunks = await retriever.search(" ".join(terms), settings.RAG_TOP_K)

        return {
            "correlation": correlation.model_dump(mode="json"),
            "retrieved_chunks": [c.model_dump(mode="json") for c in chunks],
            "degraded": degraded,
        }

    # ------------------------------------------------------------------
    # 2. diagnose_rca (D7 structured LLM + D5 citation validation + D8
    #    row-4 enforcement). The best-effort ingest push MOVED to the
    #    policy gate (v3 D3): the policy outcome exists only at the gate,
    #    so the pushed incident carries it there.
    # ------------------------------------------------------------------

    async def _ingest_incident_best_effort(
        state: GraphState,
        rca: RCAResult,
        dry_run: DryRunPayload | None,
        decision: PolicyDecision,
    ) -> str | None:
        """v1 behavior kept (design node body): POST the MOUNTED openwindow
        ingest view — never the unmounted ninja duplicate (deleted in D11).
        201 -> ``incident_id = str(data["id"])``; the view's 10-minute
        (root_cause, target_resource) idempotency guard answers
        DUPLICATE_IGNORED with the existing id — handled identically (any
        201). Any failure logs a warning and leaves incident_id None: the
        analysis never fails because the tracker is down.

        v3 D3: called from the policy gate (not diagnose) — the policy
        outcome exists only at the gate — so the payload additively carries
        ``policy_mode`` + ``policy_reason`` (null where the policy produced
        no reason text)."""
        payload: dict[str, Any] = {
            "root_cause": rca.root_cause,
            "confidence": rca.confidence,
            "target_resource": state.incident.service,
            "citations": [c.model_dump(mode="json") for c in rca.evidence_citations],
            "raw_log": state.incident.raw_log,
            "policy_mode": decision.mode,
            "policy_reason": "; ".join(decision.reasons) or None,
        }
        if dry_run is not None:
            payload["dry_run_payload"] = dry_run.model_dump(mode="json")
        try:
            resp = await http.post(
                f"{settings.OPENWINDOW_URL}/api/v1/incidents", json=payload
            )
        except httpx.TransportError as exc:
            log.warning(
                "ingest: openwindow unreachable (%r) — incident_id stays null",
                exc,
            )
            return None
        if resp.status_code != 201:
            log.warning(
                "ingest: openwindow answered %d — incident_id stays null",
                resp.status_code,
            )
            return None
        try:
            data = resp.json()
            return str(data["id"])
        except (ValueError, KeyError, TypeError) as exc:
            log.warning(
                "ingest: 201 but the body carried no id (%r) — incident_id "
                "stays null",
                exc,
            )
            return None

    async def diagnose_rca(state: GraphState) -> dict[str, Any]:
        degraded = state.degraded
        try:
            out = await llm.complete_structured(LLMRCAOutput, _build_messages(state))
        except LLMUnavailable as exc:
            # D7 fallback contract: constructed SERVER-side — the strict
            # target (LLMRCAOutput) is never involved on this path, so a
            # hallucinated fallback/pre-verified state cannot ride through.
            rca = RCAResult(
                root_cause="llm_unavailable",
                confidence=0.0,
                dry_run_action="manual_review",
                reasoning=(
                    f"structured LLM unavailable ({exc.reason}) — fallback "
                    "RCA, manual review required (D7)"
                ),
                fallback=True,
                fallback_reason=exc.reason,
                evidence_citations=_trace_citations(state),
            )
            degraded = True
        else:
            # from_llm attaches verified=False / fallback=False /
            # fallback_reason=None server-side (D7).
            rca = RCAResult.from_llm(out)

        # D5 citation validation — real signature (db, citations,
        # confidence): each dropped chunk citation drops + halves
        # confidence (compounding); trace/log citations pass through.
        cited_chunks_before = sum(
            1 for c in rca.evidence_citations if c.kind == "chunk"
        )
        validation = await validate_citations(db, rca.evidence_citations, rca.confidence)
        rca.evidence_citations = validation.citations
        rca.confidence = validation.confidence
        if validation.dropped:
            log.warning(
                "diagnose_rca: %d citation(s) dropped (confidence halved "
                "per drop): %s",
                len(validation.dropped),
                "; ".join(validation.dropped),
            )

        # D8 row 4, enforced HERE (design node body): all chunk citations
        # failed -> no verified evidence -> manual_review regardless of
        # the proposed action. "All failed" = chunk citations existed and
        # none survived; ZERO citations is not "all failed" — that is D8's
        # fail-safe default row's territory (the gate decides it).
        surviving_chunks = sum(1 for c in validation.citations if c.kind == "chunk")
        if cited_chunks_before > 0 and surviving_chunks == 0:
            log.warning(
                "diagnose_rca: all %d chunk citation(s) failed validation — "
                "forcing manual_review (D8 row 4 via D5 downgrade)",
                cited_chunks_before,
            )
            rca.dry_run_action = "manual_review"

        dry_run: DryRunPayload | None = None
        if rca.dry_run_action != "manual_review":
            # build_dry_run runs HERE (prepare/low — pure payload
            # construction), not at execute time: policy_gate freezes this
            # payload into operations.dry_run_json (NOT NULL) — an
            # operation must never exist without its frozen payload (D14),
            # and the gate is pure-until-interrupt, so the payload has to
            # be in state before the gate runs.
            try:
                dr = await client.call_tool(
                    "build_dry_run",
                    {
                        "action": rca.dry_run_action,
                        "target": state.incident.service,
                    },
                )
            except Exception as exc:  # noqa: BLE001 — unmapped fault, same pattern
                log.warning(
                    "diagnose_rca: build_dry_run raised (%r) — forcing "
                    "manual_review",
                    exc,
                )
                dr = None
            if dr is None or dr.is_error:
                # Same mutation pattern as all-citations-failed: no payload
                # -> no operation -> MANUAL_REVIEW; visible via degraded +
                # warning log.
                if dr is not None:
                    log.warning(
                        "diagnose_rca: build_dry_run failed (%s) — forcing "
                        "manual_review",
                        _result_error_text(dr),
                    )
                rca.dry_run_action = "manual_review"
                degraded = True
            else:
                dry_run = DryRunPayload.model_validate(dr.structured_content)

        return {
            "rca": rca.model_dump(mode="json"),
            "dry_run": dry_run.model_dump(mode="json") if dry_run else None,
            "degraded": degraded or rca.fallback,
        }

    # ------------------------------------------------------------------
    # 3. policy_gate (D8 pure decision + D14 operation/approval writes +
    #    the D9 claim protocol + the v3 D3 ingest push). Pure until the
    #    interrupt: every write before it is insert-if-absent or a read,
    #    and the one side effect (the best-effort ingest push) is guarded
    #    at node entry, so resume's re-execution-from-the-top is
    #    idempotent (the gate-purity regression guard pins it).
    # ------------------------------------------------------------------

    async def policy_gate(state: GraphState) -> dict[str, Any]:
        # v3 D3 replay guard — checked at node entry, BEFORE any write of
        # this execution: a prior approval or operation row for the
        # thread_id means this is a Command(resume=...) replay (LangGraph
        # re-executes an interrupted node from the top), and the ingest
        # push must NOT fire again — an approval landing after the ingest
        # dedupe window but within the approval TTL would otherwise create
        # a duplicate incident. The explicit entry read (not the operation
        # insert's _inserted flag) covers all three outcomes uniformly —
        # MANUAL_REVIEW returns before that insert.
        prior_approval = await get_approval(db, state.thread_id)
        prior_operation = (
            None
            if prior_approval is not None
            else await get_operation_by_thread(db, state.thread_id)
        )
        is_replay = prior_approval is not None or prior_operation is not None

        # D8 — pure decision; deterministic given the RCA.
        decision = decide_policy(
            state.rca, confidence_threshold=settings.CONFIDENCE_AUTO_THRESHOLD
        )

        async def _push() -> str | None:
            """The guarded best-effort ingest (v3 D3): fires ONLY on
            initial gate entry; None on a replay or any failure."""
            if is_replay:
                return None
            return await _ingest_incident_best_effort(
                state, state.rca, state.dry_run, decision
            )

        if decision.mode == "MANUAL_REVIEW":
            # No operation: nothing was decided (D14 — an operation exists
            # only when a decision was made). The push still fires —
            # every policy path lands the incident with its outcome
            # (v3 D3); the guard is vacuous here (MANUAL_REVIEW writes no
            # rows and never interrupts).
            incident_id = await _push()
            return {
                "policy": decision.model_dump(mode="json"),
                "incident_id": incident_id,
            }

        rca = state.rca
        action = rca.dry_run_action
        # Non-None by construction: a whitelisted action reached
        # state.dry_run or was mutated to manual_review upstream
        # (diagnose_rca), and MANUAL_REVIEW never creates an operation.
        # "high" is the fail-safe if that ever breaks.
        risk_class = decision.risk_class or "high"

        # D14 — insert-if-absent keyed on thread_id (UNIQUE): gate
        # re-execution never duplicates or mutates the row (D4 rule 1);
        # replays resolve to the SAME operation_id. FREEZE: dry_run_json =
        # state.dry_run, built at diagnose_rca.
        # tasks.md 5.4 — evidence_json carries rca_summary too: the
        # /api/v1/approvals handler composes ApprovalItem from the row
        # alone (no checkpoint access), and rca_summary must be the SAME
        # string the interrupt payload carries (one derivation, one place).
        rca_summary = f"{rca.root_cause} — {rca.reasoning[:200]}"
        _inserted, op_id = await insert_operation_if_absent(
            db,
            thread_id=state.thread_id,
            incident_fp=state.incident.fingerprint,
            service=state.incident.service,
            action=action,
            target=state.incident.service,
            risk_class=risk_class,
            dry_run_json=json.dumps(
                state.dry_run.model_dump(mode="json") if state.dry_run else {}
            ),
            model=settings.QWEN_MODEL,
            approval_ref=state.thread_id,
            trace_id=state.incident.trace_id,
            evidence_json=json.dumps(
                {
                    "citations": [
                        c.model_dump(mode="json") for c in rca.evidence_citations
                    ],
                    "trace_id": state.incident.trace_id,
                    "request_id": state.incident.request_id,
                    "rca_summary": rca_summary,
                }
            ),
        )

        if decision.mode == "AUTO":
            # D8: AUTO synthesizes an approval row so execute_remediation's
            # server-side check (D4 rule 4) has a uniform thing to validate
            # — one lifecycle, one table, every execution authorized by a
            # row. mode="auto" is the COLUMN vocabulary (the handler maps
            # it to attempt mode "auto"); approved_by="policy"; expires_at
            # = created + TTL because the handler's TTL gate runs on the
            # FIRST execution only (the operation starts PENDING).
            await insert_approval_if_absent(
                db,
                thread_id=state.thread_id,
                incident_fp=state.incident.fingerprint,
                service=state.incident.service,
                action=action,
                target=state.incident.service,
                risk_class=risk_class,
                confidence=rca.confidence,
                mode="auto",
                status="AUTO_APPROVED",
                approved_by="policy",
                trace_id=state.incident.trace_id,
                expires_at=_ttl_text(settings.APPROVAL_TTL_MINUTES),
            )
            # v3 D3 — every policy path lands the incident with its
            # outcome. AUTO never interrupts, so the id rides the node's
            # return into state (no row persistence needed — there is no
            # resume replay to read it back from).
            incident_id = await _push()
            return {
                "policy": decision.model_dump(mode="json"),
                "operation_id": op_id,
                "incident_id": incident_id,
            }

        # APPROVAL_REQUIRED: PENDING row with a TTL. The interrupt payload
        # reads expires_at FROM THE ROW — on gate re-execution the
        # insert-if-absent leaves the row untouched, so the payload is
        # byte-identical across runs (a recomputed now+TTL would drift).
        await insert_approval_if_absent(
            db,
            thread_id=state.thread_id,
            incident_fp=state.incident.fingerprint,
            service=state.incident.service,
            action=action,
            target=state.incident.service,
            risk_class=risk_class,
            confidence=rca.confidence,
            mode="approval",
            status="PENDING",
            trace_id=state.incident.trace_id,
            expires_at=_ttl_text(settings.APPROVAL_TTL_MINUTES),
        )
        row = await get_approval(db, state.thread_id)
        # The row is guaranteed present: just inserted, or pre-existing
        # from a prior gate execution on this thread (insert-if-absent
        # never mutates).
        # v3 D3 — the push fires AFTER the approval row is written and
        # BEFORE the interrupt: an approval landing after the ingest
        # dedupe window but within the approval TTL would otherwise
        # duplicate the incident. The id is persisted on the row because
        # an interrupted node's update never lands — the resume replay
        # below re-reads it from the row. On a replay _push() is None
        # (entry guard) and the guarded set skips (WHERE incident_id IS
        # NULL), so neither the POST nor the write fires twice.
        incident_id = await _push()
        if incident_id is not None:
            await set_approval_incident_id(db, state.thread_id, incident_id)
        payload = ApprovalInterruptPayload(
            thread_id=state.thread_id,
            operation_id=op_id,
            incident_fp=state.incident.fingerprint,
            service=state.incident.service,
            action=action,
            target=state.incident.service,
            risk_class=risk_class,
            confidence=rca.confidence,
            rca_summary=rca_summary,
            citations=rca.evidence_citations,
            dry_run=state.dry_run.model_dump(mode="json") if state.dry_run else {},
            expires_at=parse_utc(row["expires_at"]),
        )
        # PAUSES HERE (pre-commit validation, D2): a malformed resume
        # leaves the interrupt pending and retryable — response_schema
        # validates at the resume boundary, so the value arriving here is
        # schema-valid by construction.
        resume_value = interrupt(
            payload.model_dump(mode="json"), response_schema=ApprovalDecision
        )
        decision_in = ApprovalDecision.model_validate(resume_value)

        # CLAIM PROTOCOL (D9): /api/v1/execute already recorded the
        # decision — a single conditional UPDATE (PENDING ->
        # APPROVED/REJECTED WHERE expires_at > now) — and resumes only
        # when the claim landed. The gate NEVER writes the decision; it
        # verifies the claim, so no transition has two writers (a second
        # dashboard click or a replayed POST races nothing here).
        row = await get_approval(db, state.thread_id)
        if row is None or row["status"] not in ("APPROVED", "REJECTED"):
            # Defensive: no claim landed (stale/forged Command, or the row
            # was settled between claim and resume). Nothing is decided
            # here — expire the operation (guarded transition; a miss
            # means another writer settled it first) and terminate through
            # finalize; no handler invocation ever runs.
            await transition_operation(
                db, op_id, to_status="EXPIRED", from_statuses=("PENDING",)
            )
            return {
                "policy": decision.model_dump(mode="json"),
                "approval": None,
                "incident_id": row["incident_id"] if row is not None else None,
            }
        approved = row["status"] == "APPROVED"  # the claimed ROW decides, not the resume value
        if not approved:
            await transition_operation(
                db, op_id, to_status="REJECTED", from_statuses=("PENDING",)
            )
        return {
            "policy": decision.model_dump(mode="json"),
            "approval": decision_in.model_dump(mode="json"),
            # v3 D3 — the id the initial entry's push persisted on the
            # row, read back here: this is the gate update that LANDS on
            # resume (the initial run's never did), so execute_remediation
            # (EXECUTED status write) and finalize (ROI write-back) get it.
            "incident_id": row["incident_id"],
        }

    # ------------------------------------------------------------------
    # 4. execute_remediation (D6 single invocation path; D14 lifecycle).
    # ------------------------------------------------------------------

    async def _openwindow_incident_executed(incident_id: str) -> None:
        """The ONLY incident-status write in the graph (single writer —
        D9's philosophy across services) via openwindow's guarded route
        (Task 5.5): NEW|APPROVED -> EXECUTED; idempotent 200 on EXECUTED;
        409/404 otherwise. Non-200 / transport failure -> warning log,
        never a graph failure: a tracker display write must not fail a real
        execution. No retry (status-checked, no retry)."""
        url = f"{settings.OPENWINDOW_URL}/api/v1/incidents/{incident_id}/status"
        try:
            resp = await http.post(url, json={"status": "EXECUTED"})
        except httpx.TransportError as exc:
            log.warning(
                "incident status write: openwindow unreachable (%r) — the "
                "operation record remains the outcome of record",
                exc,
            )
            return
        if resp.status_code != 200:
            log.warning(
                "incident status write: openwindow answered %d — the "
                "operation record remains the outcome of record",
                resp.status_code,
            )

    async def execute_remediation(state: GraphState) -> dict[str, Any]:
        # The dry-run payload is state.dry_run — built at diagnose_rca,
        # frozen by policy_gate into the operation row. NEVER rebuilt
        # here: the tool reads the frozen copy from operations.dry_run_json
        # server-side (it never accepts a caller-supplied one), and the
        # executed action must match the approved payload exactly.
        try:
            res = await client.call_tool(
                "execute_remediation",
                {
                    "action": state.rca.dry_run_action,
                    "target": state.incident.service,
                    "approval_id": state.thread_id,
                },
            )
        except Exception as exc:  # noqa: BLE001 — never crash the graph here
            log.warning(
                "execute: tool raised (%r) — lifecycle outcome, degraded, "
                "never a blind retry",
                exc,
            )
            return {"degraded": True}
        if res.is_error:
            # ToolError conflict (live EXECUTING), server-side approval
            # rejection, or handler failure surfaced as is_error. Map to a
            # lifecycle outcome and route to finalize; never raise through
            # the graph (D7's never-5xx extends to the tool surface).
            log.warning("execute: tool error — %s", _result_error_text(res))
            return {"degraded": True}
        # Pydantic return annotation on the handler — a bare dict would
        # yield structured_content=None even on success (Interfaces, tool
        # contracts). The attempt payload is the attempt-row dict merged
        # with the operation's immutable fields (store.attempt_record);
        # the node validates it and NEVER re-reads the store.
        result = ExecuteToolResult.model_validate(res.structured_content)
        record = ExecutionRecord.model_validate(result.attempt)
        if (
            state.incident_id is not None
            and result.status in ("EXECUTED", "ALREADY_SUCCEEDED")
        ):
            # Operation success -> incident EXECUTED. FAILED/UNKNOWN write
            # NOTHING to the incident (Incident.Status has no such values
            # — the operation record tracks the outcome, D14).
            await _openwindow_incident_executed(state.incident_id)
        return {
            "execution": record.model_dump(mode="json"),
            "operation_id": result.operation_id,
        }

    # ------------------------------------------------------------------
    # 5. finalize (D10 ROI + checked write-back).
    # ------------------------------------------------------------------

    async def finalize(state: GraphState) -> dict[str, Any]:
        roi = await compute_roi(db, state)
        if state.incident_id is None:
            # ingest failed -> no incident to key on
            roi.writeback_status = "not_attempted"
        else:
            # keyed by incident id — POST /api/v1/incidents/{id}/roi
            # (D10: status-checked, one retry; v1 keyed by fingerprint
            # nowhere — the mounted route takes the id).
            ok = await write_back_roi(
                http,
                openwindow_url=settings.OPENWINDOW_URL,
                incident_id=state.incident_id,
                roi=roi,
            )
            roi.writeback_status = "ok" if ok else "failed"
        return {"roi": roi.model_dump(mode="json")}

    return {
        "correlate_and_retrieve": correlate_and_retrieve,
        "diagnose_rca": diagnose_rca,
        "policy_gate": policy_gate,
        "execute_remediation": execute_remediation,
        "finalize": finalize,
    }
