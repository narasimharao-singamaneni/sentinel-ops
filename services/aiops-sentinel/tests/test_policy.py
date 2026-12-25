"""Task 5.3 — the D8 policy table as pure unit tests.

``decide_policy`` is a pure function of the RCA (no I/O, no LLM, no
randomness), so every branch is testable without a graph, a store, or a
remote. The rows it CANNOT observe are tested where they live: the
all-citations-failed row is enforced upstream in ``diagnose_rca`` (the
validator drops failed citations, so the gate can never see the
condition) and gets a graph test in test_graph instead.
"""

from __future__ import annotations

from aiops_sentinel.graph.state import Citation, RCAResult
from aiops_sentinel.policy import decide_policy

THRESHOLD = 0.6  # settings.CONFIDENCE_AUTO_THRESHOLD default


def _rca(
    action: str = "flush_cache",
    confidence: float = 0.9,
    citations: list[Citation] | None = None,
    **extra,
) -> RCAResult:
    return RCAResult(
        root_cause="cache exhaustion",
        confidence=confidence,
        evidence_citations=citations if citations is not None else [],
        dry_run_action=action,  # type: ignore[arg-type]
        reasoning="seeded",
        **extra,
    )


def _verified_chunk_citation() -> Citation:
    return Citation(kind="chunk", ref="chunk-1", quote="cache exhausted", verified=True)


# ---------------------------------------------------------------------------
# Row 1 — non-whitelisted action
# ---------------------------------------------------------------------------


def test_manual_review_action_is_manual_review() -> None:
    # The LLM's own manual_review proposal: not in the whitelist -> row 1.
    decision = decide_policy(_rca(action="manual_review"), confidence_threshold=THRESHOLD)
    assert decision.mode == "MANUAL_REVIEW"
    assert decision.risk_class is None
    assert decision.reasons  # the approver sees WHY


def test_non_whitelisted_action_is_manual_review() -> None:
    # Defense in depth: RCAResult's Literal rejects an unknown action at
    # construction, so this row is only reachable via a validation bypass
    # (model_copy / model_construct). The whitelist check inside the policy
    # is what stops it — same posture as the handler's own re-check.
    rca = RCAResult.model_construct(
        root_cause="x",
        confidence=0.9,
        evidence_citations=[],
        dry_run_action="reboot_node",
        reasoning="bypassed",
        fallback=False,
        fallback_reason=None,
    )
    decision = decide_policy(rca, confidence_threshold=THRESHOLD)
    assert decision.mode == "MANUAL_REVIEW"
    assert decision.risk_class is None


# ---------------------------------------------------------------------------
# Row 2 — HIGH-risk actions (v5 D3: table-driven, not a per-action hardcode)
# ---------------------------------------------------------------------------


def test_reset_pool_requires_approval() -> None:
    decision = decide_policy(
        _rca(action="reset_pool", citations=[_verified_chunk_citation()]),
        confidence_threshold=THRESHOLD,
    )
    assert decision.mode == "APPROVAL_REQUIRED"
    assert decision.risk_class == "high"


def test_any_high_risk_action_routes_to_approval_never_auto() -> None:
    # v5 D3 (M2): row 2 is a risk-class lookup against the declared
    # _ACTION_RISK table — ANY action declared HIGH routes to
    # APPROVAL_REQUIRED automatically, even with confidence above the
    # threshold and a verified citation (the state that would AUTO a
    # low-risk action). Mutate-and-restore: decide_policy reads the module
    # globals at call time, so an in-place table edit is the honest seam
    # (no mocks anywhere).
    from aiops_sentinel import policy

    original_risk = dict(policy._ACTION_RISK)
    original_whitelist = policy._ACTION_WHITELIST
    try:
        policy._ACTION_RISK["purge_audit_log"] = "high"
        policy._ACTION_WHITELIST = frozenset(policy._ACTION_RISK)
        # model_construct: RCAResult's Literal rejects an unknown action —
        # the same validation bypass the whitelist re-checks defend (row 1).
        rca = RCAResult.model_construct(
            root_cause="audit log growing unbounded",
            confidence=0.95,
            evidence_citations=[_verified_chunk_citation()],
            dry_run_action="purge_audit_log",
            reasoning="bypassed",
            fallback=False,
            fallback_reason=None,
        )
        decision = decide_policy(rca, confidence_threshold=THRESHOLD)
        assert decision.mode == "APPROVAL_REQUIRED"  # never AUTO
        assert decision.risk_class == "high"
        assert any("purge_audit_log" in r for r in decision.reasons)
    finally:
        policy._ACTION_RISK.clear()
        policy._ACTION_RISK.update(original_risk)
        policy._ACTION_WHITELIST = original_whitelist


# ---------------------------------------------------------------------------
# Row 3 — fallback beats the confidence row (ordering is semantic)
# ---------------------------------------------------------------------------


def test_fallback_rca_is_manual_review_even_above_threshold() -> None:
    # A fallback reports confidence 0.0; without the row-3 ordering it
    # would land in APPROVAL_REQUIRED (row 5), contradicting D7.
    decision = decide_policy(
        _rca(confidence=0.0, fallback=True, fallback_reason="llm_unavailable"),
        confidence_threshold=THRESHOLD,
    )
    assert decision.mode == "MANUAL_REVIEW"


# ---------------------------------------------------------------------------
# Row 5 — confidence below the floor
# ---------------------------------------------------------------------------


def test_low_confidence_requires_approval() -> None:
    decision = decide_policy(
        _rca(confidence=0.3, citations=[_verified_chunk_citation()]),
        confidence_threshold=THRESHOLD,
    )
    assert decision.mode == "APPROVAL_REQUIRED"
    assert decision.risk_class == "low"


def test_certify_threshold_forces_approval_path() -> None:
    # certify runs SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1 — a config knob,
    # not a mock: even a perfect 1.0-confidence RCA cannot AUTO.
    decision = decide_policy(
        _rca(confidence=1.0, citations=[_verified_chunk_citation()]),
        confidence_threshold=1.1,
    )
    assert decision.mode == "APPROVAL_REQUIRED"


# ---------------------------------------------------------------------------
# Row 6 — AUTO: whitelisted low-risk + >= threshold + >= 1 verified citation
# ---------------------------------------------------------------------------


def test_auto_requires_verified_citation() -> None:
    decision = decide_policy(
        _rca(citations=[_verified_chunk_citation()]), confidence_threshold=THRESHOLD
    )
    assert decision.mode == "AUTO"
    assert decision.risk_class == "low"


def test_unverified_chunk_citation_does_not_qualify() -> None:
    # verified is attached by validate_citations (D5), never by the LLM —
    # an unverified chunk citation is not evidence.
    unverified = Citation(kind="chunk", ref="chunk-1", quote="q", verified=False)
    decision = decide_policy(_rca(citations=[unverified]), confidence_threshold=THRESHOLD)
    assert decision.mode == "MANUAL_REVIEW"


def test_trace_citations_do_not_qualify() -> None:
    # Trace/log citations pass validation unchanged (D5) but never VERIFY —
    # AUTO's evidence requirement is a runbook citation specifically.
    decision = decide_policy(
        _rca(citations=[Citation(kind="trace", ref="trace-1")]),
        confidence_threshold=THRESHOLD,
    )
    assert decision.mode == "MANUAL_REVIEW"


# ---------------------------------------------------------------------------
# Row 7 — fail-safe default (the tasks.md negative case)
# ---------------------------------------------------------------------------


def test_zero_citations_never_auto() -> None:
    # RCAResult(confidence=0.9, evidence_citations=[]) -> MANUAL_REVIEW.
    # D5 halves confidence only when citations FAIL validation; zero
    # citations means nothing to validate — the vacuous reading would
    # auto-execute with zero evidence.
    decision = decide_policy(_rca(confidence=0.9), confidence_threshold=THRESHOLD)
    assert decision.mode == "MANUAL_REVIEW"
    assert decision.risk_class == "low"