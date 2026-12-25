"""D8 policy engine — the decision table, evaluated in ``policy_gate``.

A PURE function of the RCA — action, confidence, fallback flag,
citation-validation state — plus the action whitelist. No I/O, no LLM, no
randomness: deterministic given state, which is what makes the gate's
re-execution-on-resume safe (D4 rule 1) and certify's HITL proof
deterministic. First match wins; the table ends in an explicit fail-safe
default.

Two design notes carried over verbatim:

- Row 4 (all runbook citations failed validation) is NOT gate-evaluable:
  the validator *drops* failed citations, so the gate cannot distinguish
  "every runbook citation failed" from "never cited". ``diagnose_rca``
  enforces it upstream (forces ``dry_run_action="manual_review"`` at
  validation time), so an all-failed RCA arrives at the gate as row 1.
  The row is not restated here because it can never match.
- The ordering of row 3 (fallback) BEFORE the confidence row is semantic:
  a fallback RCA reports confidence 0.0, and the threshold row would
  swallow it into APPROVAL_REQUIRED, contradicting D7 (fallback ->
  manual_review).

Risk classes are declared PER ACTION here (flagged in tasks.md 5.3): the
design says "risk class from registry metadata", but the registry's
``risk_class`` is per-TOOL (``execute_remediation_def`` = "high") — there
is no per-action risk anywhere in the registry, and the whitelist lives
inside the policy per D8. Runbook frontmatter ``risk_class`` is a hint
surfaced to the approver, never a routing input.
"""

from __future__ import annotations

from .graph.state import PolicyDecision, RCAResult

# D8 — the remediation whitelist and its per-action risk classes. The
# whitelist IS the risk map's key set: adding an action is a code change
# here (correct for a whitelist philosophy — D8's trade-off).
_ACTION_RISK: dict[str, str] = {
    "flush_cache": "low",
    "reset_pool": "high",  # affects shared pool state
}
_ACTION_WHITELIST: frozenset[str] = frozenset(_ACTION_RISK)


def decide_policy(
    rca: RCAResult, *, confidence_threshold: float
) -> PolicyDecision:
    """The D8 table, first match wins. ``confidence_threshold`` is
    ``SENTINEL_CONFIDENCE_AUTO_THRESHOLD`` (default 0.6; certify runs 1.1
    to force the approval path — a config knob, not a mock)."""
    action = rca.dry_run_action

    # Row 1 — action not in the whitelist -> MANUAL_REVIEW. (An
    # all-citations-failed RCA arrives here: diagnose_rca forced its
    # action to manual_review upstream.)
    if action not in _ACTION_WHITELIST:
        return PolicyDecision(
            mode="MANUAL_REVIEW",
            risk_class=None,
            reasons=[f"action {action!r} is not in the remediation whitelist"],
        )

    risk = _ACTION_RISK[action]

    # Row 2 — HIGH-risk action (v5 D3: a lookup against the declared
    # _ACTION_RISK table, NOT a per-action hardcode) -> approval. The
    # table is the contract: any action declared HIGH routes here
    # automatically, so a future HIGH action cannot slip into AUTO by
    # forgetting a row edit.
    if risk == "high":
        return PolicyDecision(
            mode="APPROVAL_REQUIRED",
            risk_class=risk,
            reasons=[
                f"{action} is high risk — approval required (D8)"
            ],
        )

    # Row 3 — fallback RCA -> MANUAL_REVIEW. Evaluated BEFORE the
    # confidence row: a fallback reports confidence 0.0 and would be
    # swallowed into APPROVAL_REQUIRED otherwise (contradicts D7).
    if rca.fallback:
        return PolicyDecision(
            mode="MANUAL_REVIEW",
            risk_class=risk,
            reasons=[
                f"RCA is a fallback ({rca.fallback_reason}) — manual "
                "review (D7/D8)"
            ],
        )

    # Row 4 — all runbook citations failed: enforced upstream in
    # diagnose_rca, arrives as row 1 (module docstring). No row here.

    # Row 5 — confidence below the auto-approve floor, post-D5 halving.
    # Partial citation failure lands here by arithmetic: each dropped
    # citation halves confidence, and any halved value <= 1.0 stays < the
    # threshold, so no special case is needed.
    if rca.confidence < confidence_threshold:
        return PolicyDecision(
            mode="APPROVAL_REQUIRED",
            risk_class=risk,
            reasons=[
                f"confidence {rca.confidence:.2f} below auto-approve "
                f"threshold {confidence_threshold:.2f} — approval required "
                "(D8)"
            ],
        )

    # Row 6 — whitelisted low-risk action + confidence >= threshold + at
    # least ONE verified runbook citation -> AUTO.
    verified_chunk_citation = any(
        c.kind == "chunk" and c.verified for c in rca.evidence_citations
    )
    if verified_chunk_citation:
        return PolicyDecision(
            mode="AUTO",
            risk_class=risk,
            reasons=[
                f"whitelisted low-risk action {action!r} with confidence "
                f"{rca.confidence:.2f} >= {confidence_threshold:.2f} and at "
                "least one verified runbook citation — auto-execute (D8)"
            ],
        )

    # Row 7 — fail-safe default: any state the rows above do not match.
    # Zero citations (sloppy or degenerate — ``citations: []`` with
    # confidence 0.9) lands HERE, never AUTO: D5 halves confidence only
    # when citations FAIL validation, and zero citations means nothing to
    # validate — the vacuous reading would auto-execute with zero
    # evidence (D8's closed hole, pinned by test_policy).
    return PolicyDecision(
        mode="MANUAL_REVIEW",
        risk_class=risk,
        reasons=[
            "no verified runbook citation — fail-safe manual review (D8)"
        ],
    )
