# The Policy Gate

The policy gate is the deterministic decision point of the RCA pipeline: it turns an RCA result into one of three dispositions — **AUTO** (execute now), **APPROVAL_REQUIRED** (pause for a human), **MANUAL_REVIEW** (no execution, ever) — without any LLM, I/O, or randomness in the loop. Its source is a single pure function, `decide_policy` in `services/aiops-sentinel/aiops_sentinel/policy.py` (138 lines).

The module docstring states the contract:

```python
"""D8 policy engine — the decision table, evaluated in ``policy_gate``.

A PURE function of the RCA — action, confidence, fallback flag,
citation-validation state — plus the action whitelist. No I/O, no LLM, no
randomness: deterministic given state, which is what makes the gate's
re-execution-on-resume safe (D4 rule 1) and certify's HITL proof
deterministic. First match wins; the table ends in an explicit fail-safe
default.
```

Determinism is a load-bearing property, not a nicety: the gate re-executes when a paused run resumes after approval (LangGraph replays the node), and it must return the *same* decision every time or the interrupt/resume contract breaks. Certify's HITL proof relies on it too.

## The whitelist and risk map

The remediation whitelist and its per-action risk classes live *inside* the policy module (decision D8):

```python
# D8 — the remediation whitelist and its per-action risk classes. The
# whitelist IS the risk map's key set: adding an action is a code change
# here (correct for a whitelist philosophy — D8's trade-off).
_ACTION_RISK: dict[str, str] = {
    "flush_cache": "low",
    "reset_pool": "high",  # affects shared pool state
}
_ACTION_WHITELIST: frozenset[str] = frozenset(_ACTION_RISK)
```

> Two whitelists exist: this one (Sentinel side, owns routing) and `_WHITELIST = ("flush_cache", "reset_pool")` in `services/person-api/app/remediation.py` (target side, owns execution). They must be edited together when adding an action — see [person-api.md](../services/person-api.md#remediation-endpoint) and [hitl-and-execution.md](../concepts/hitl-and-execution.md).

The docstring also records why risk is declared per *action* here rather than read from tool registry metadata: the registry's `risk_class` is per-tool (`execute_remediation_def` = "high"), there is no per-action risk anywhere in the registry — and runbook frontmatter `risk_class` is a hint surfaced to the approver, never a routing input.

## The decision function

```python
def decide_policy(
    rca: RCAResult, *, confidence_threshold: float
) -> PolicyDecision:
    """The D8 table, first match wins. ``confidence_threshold`` is
    ``SENTINEL_CONFIDENCE_AUTO_THRESHOLD`` (default 0.6; certify runs 1.1
    to force the approval path — a config knob, not a mock)."""
    action = rca.dry_run_action
```

Inputs, traced to `RCAResult` in `services/aiops-sentinel/aiops_sentinel/graph/state.py`:

| Input | Origin |
|---|---|
| `rca.dry_run_action` | The LLM's recommended action (validated against the whitelist by row 1) |
| `rca.confidence` | LLM-reported confidence, **post-D5 halving** (see below) |
| `rca.fallback`, `rca.fallback_reason` | Set when the LLM path degraded (`llm_unavailable` / `timeout` / `validation_failed`) |
| `rca.evidence_citations` | Runbook/trace citations with `verified` flags set by citation validation |
| `confidence_threshold` | `Settings.CONFIDENCE_AUTO_THRESHOLD`, default `0.6` |

## The decision table

First match wins. The code's own row numbering is preserved below (it skips Row 4 — enforced upstream, explained after the table):

| Row | Condition | Outcome | Reason text (verbatim prefix) |
|---|---|---|---|
| 1 | action not in `_ACTION_WHITELIST` | `MANUAL_REVIEW` | `action '...' is not in the remediation whitelist` |
| 2 | action risk is `high` | `APPROVAL_REQUIRED` | `... is high risk — approval required (D8)` |
| 3 | `rca.fallback` is true | `MANUAL_REVIEW` | `RCA is a fallback (...) — manual review (D7/D8)` |
| 4 | *(no code — enforced upstream)* | *(arrives as row 1)* | — |
| 5 | `confidence < threshold` | `APPROVAL_REQUIRED` | `confidence ... below auto-approve threshold ... — approval required (D8)` |
| 6 | ≥1 verified **chunk** (runbook) citation | `AUTO` | `whitelisted low-risk action '...' with confidence ... — auto-execute (D8)` |
| 7 | fail-safe default | `MANUAL_REVIEW` | `no verified runbook citation — fail-safe manual review (D8)` |

Row 1 (whitelist):

```python
    # Row 1 — action not in the whitelist -> MANUAL_REVIEW. (An
    # all-citations-failed RCA arrives here: diagnose_rca forced its
    # action to manual_review upstream.)
    if action not in _ACTION_WHITELIST:
        return PolicyDecision(
            mode="MANUAL_REVIEW",
            risk_class=None,
            reasons=[f"action {action!r} is not in the remediation whitelist"],
        )
```

Row 2 routes by the declared table, not a per-action hardcode — "a future HIGH action cannot slip into AUTO by forgetting a row edit":

```python
    # Row 2 — HIGH-risk action (v5 D3: a lookup against the declared
    # _ACTION_RISK table, NOT a per-action hardcode) -> approval. The
    # table is the contract: any action declared HIGH routes here
    # automatically, so a future HIGH action cannot slip into AUTO by
    # forgetting a row edit.
    if risk == "high":
```

Row 6's AUTO condition — the only path to automatic execution:

```python
    # Row 6 — whitelisted low-risk action + confidence >= threshold + at
    # least ONE verified runbook citation -> AUTO.
    verified_chunk_citation = any(
        c.kind == "chunk" and c.verified for c in rca.evidence_citations
    )
    if verified_chunk_citation:
```

Row 7 closes the vacuous-evidence hole — zero citations can never AUTO:

```python
    # Row 7 — fail-safe default: any state the rows above do not match.
    # Zero citations (sloppy or degenerate — ``citations: []`` with
    # confidence 0.9) lands HERE, never AUTO: D5 halves confidence only
    # when citations FAIL validation, and zero citations means nothing to
    # validate — the vacuous reading would auto-execute with zero
    # evidence (D8's closed hole, pinned by test_policy).
```

## Why the table skips Row 4

The module docstring:

```python
- Row 4 (all runbook citations failed validation) is NOT gate-evaluable:
  the validator *drops* failed citations, so the gate cannot distinguish
  "every runbook citation failed" from "never cited". ``diagnose_rca``
  enforces it upstream (forces ``dry_run_action="manual_review"`` at
  validation time), so an all-failed RCA arrives at the gate as row 1.
  The row is not restated here because it can never match.
```

So the visible code numbering runs 1, 2, 3, 5, 6, 7 — Row 4 exists in the design vocabulary but is structurally unreachable in the gate. The code keeps a placeholder comment where the row would be:

```python
    # Row 4 — all runbook citations failed: enforced upstream in
    # diagnose_rca, arrives as row 1 (module docstring). No row here.
```

## Ordering is semantic

Two ordering rules are deliberate, both documented in the docstring:

```python
- The ordering of row 3 (fallback) BEFORE the confidence row is semantic:
  a fallback RCA reports confidence 0.0, and the threshold row would
  swallow it into APPROVAL_REQUIRED, contradicting D7 (fallback ->
  manual_review).
```

And row 5's comment explains why partial citation failure needs no special case:

```python
    # Row 5 — confidence below the auto-approve floor, post-D5 halving.
    # Partial citation failure lands here by arithmetic: each dropped
    # citation halves confidence, and any halved value <= 1.0 stays < the
    # threshold, so no special case is needed.
```

The halving invariant is enforced at **boot**: `Settings.CONFIDENCE_AUTO_THRESHOLD` must be `> 0.5` or the service refuses to start (`services/aiops-sentinel/aiops_sentinel/config.py`):

```python
    @field_validator("CONFIDENCE_AUTO_THRESHOLD")
    @classmethod
    def _threshold_above_halving_floor(cls, v: float) -> float:
        if v <= 0.5:
            raise ValueError(
                f"CONFIDENCE_AUTO_THRESHOLD must be > 0.5 (got {v!r}) — "
                "the halving invariant: failed citation validation halves "
                "confidence, so any halved confidence is <= 0.5; a "
                "threshold <= 0.5 could auto-execute a halved RCA"
            )
        return v
```

## Decision flow

```mermaid
graph TD
    RCA[RCAResult<br/>action, confidence, fallback, citations] --> R1{action in whitelist?}
    R1 -->|no| MR1[MANUAL_REVIEW<br/>not whitelisted]
    R1 -->|yes| R2{risk == high?}
    R2 -->|yes| AR1[APPROVAL_REQUIRED<br/>high-risk action]
    R2 -->|no| R3{fallback RCA?}
    R3 -->|yes| MR2[MANUAL_REVIEW<br/>D7 fallback rule]
    R3 -->|no| R5{confidence >=<br/>threshold 0.6?}
    R5 -->|no| AR2[APPROVAL_REQUIRED<br/>below floor]
    R5 -->|yes| R6{>= 1 verified<br/>chunk citation?}
    R6 -->|yes| AUTO[AUTO<br/>execute now]
    R6 -->|no| MR3[MANUAL_REVIEW<br/>fail-safe default]
```

## Where the decision goes

The gate node (`policy_gate` in `services/aiops-sentinel/aiops_sentinel/graph/nodes.py`) calls `decide_policy` and then acts on the mode:

- **AUTO** — synthesizes an `AUTO_APPROVED` approval row + operation record, routes to `execute_remediation`.
- **APPROVAL_REQUIRED** — inserts a `PENDING` approval row with a TTL (`SENTINEL_APPROVAL_TTL_MINUTES`, default 30), then `interrupt()`s the graph. Full mechanics: [hitl-and-execution.md](../concepts/hitl-and-execution.md).
- **MANUAL_REVIEW** — no operation row, no execution; the incident is ingested and finalized only.

The conditional edge that consumes the decision (`services/aiops-sentinel/aiops_sentinel/graph/workflow.py`):

```python
def _route_after_gate(state: GraphState) -> str:
    """The D8 conditional edge, evaluated on the typed state. ``policy``
    is always present here (policy_gate's every return path sets it); the
    AUTO case carries ``approval is None`` by construction — the gate
    returns no approval dict on AUTO."""
    policy = state.policy
    if policy is None:
        return "finalize"  # unreachable by topology; fail-safe to finalize
    if state.approval is None and policy.mode == "AUTO":
        return "execute_remediation"
    if state.approval is not None and state.approval.approved:
        return "execute_remediation"
    return "finalize"
```

The decision is persisted on both sides: openwindow's `Incident.policy_mode` / `policy_reason` (raw passthrough — the view stores whatever the gate sent) and Sentinel's operation/approval rows. See [openwindow.md](../services/openwindow.md#data-model).

## Test pinning

`services/aiops-sentinel/tests/test_policy.py` pins the table row by row — including the two security-shaped cases: the vacuous-zero-citation case lands on row 7 (never AUTO), and every whitelist rejection lands on row 1. The threshold-as-knob behavior (certify's 1.1 override forcing the approval path) is a config value, not a test double — consistent with the no-mock rule (see [testing-strategy.md](../testing/testing-strategy.md)).

## Where to learn more

| Topic | Doc |
|---|---|
| What happens after each disposition | [hitl-and-execution.md](../concepts/hitl-and-execution.md), [incident-lifecycle.md](../guide/incident-lifecycle.md) |
| Citation halving + RCA generation | [rca-pipeline.md](rca-pipeline.md) |
| Threshold/risk config knobs | [configuration.md](../reference/configuration.md) |
| Design decision D8 rationale | [architecture.md](../dev/architecture.md) |