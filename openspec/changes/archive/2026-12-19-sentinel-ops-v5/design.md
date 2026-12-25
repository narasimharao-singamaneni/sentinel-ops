# Design

## Context

Part of the v2+v3 remediation series; carries M1, M2, M3, M6 — execution integrity. These are the three places where Sentinel claims a safety property it does not currently hold: "every execution is durably recorded and reconcilable" (M1), "high-risk actions never auto-execute" (M2), "the service's exception surface is contained" (M6). The fixes are small; the value is that each claimed invariant becomes structurally enforced instead of aspirational.

## Goals / Non-Goals

Goals:
- The ledger never diverges: every completed analysis leaves zero PENDING operations.
- HIGH-risk routing is table-driven — adding a high-risk action cannot silently become AUTO-eligible.
- The auto-threshold knob cannot be set into a broken halving invariant.
- No raw traceback ever reaches a caller; the wrapper's "only code that touches the LLM HTTP response" claim is true.

Non-Goals:
- No change to reconcile/UNKNOWN semantics — post-write timeouts stay exactly as they are.
- No new operation statuses — REJECTED, EXPIRED, FAILED already exist and are terminal.
- No change to person-api's whitelist copy (different trust domain — see D2).
- No retry-policy changes; retries remain reconciliation-gated.

## Decisions

### D1 — Settle every failure path; pre-write refusals settle to their natural terminal status

The gate inserts the operation PENDING write-ahead of any decision (`nodes.py:488`). Every handler failure path that returns degraded **without invoking the handler** SHALL first settle the row through a guarded conditional UPDATE (`WHERE thread_id = ? AND status = 'PENDING'`):

| Pre-write refusal | Settles to | Why |
|---|---|---|
| Action not whitelisted | `REJECTED` | Refused before invocation; terminal, never resurrected |
| Approval mismatch (:428) | `REJECTED` | Same |
| Approval TTL expired (:486-487) | `EXPIRED` | Matches the approval lifecycle vocabulary the row already carries |

Both statuses are already in the terminal set (`operations.py:44`: `{SUCCEEDED, FAILED, REJECTED, EXPIRED, ACKNOWLEDGED}`) and `handlers.py:470` already treats them as terminal-never-resurrected. The handler was never invoked → zero side effect → no outcome ambiguity → queueing UNKNOWN for reconciliation would be a lie (there is nothing to prove applied). Post-write paths are unchanged: timeout → UNKNOWN (reconcile queue), handler error → FAILED.

If the row is absent (a direct MCP call outside the graph), the settle is a no-op — zero rows affected, nothing to settle.

**Alternative considered:** settle all pre-write refusals to `FAILED`. Rejected — FAILED means "invoked and failed", which is false here; REJECTED/EXPIRED match the existing approval-lifecycle vocabulary and keep the operations feed honest about *why* nothing ran.

### D2 — One whitelist constant, owned by policy

`policy.py` declares `_ACTION_RISK` and the whitelist; it remains the single owner. `handlers.py` deletes `_REMEDIATION_WHITELIST` and imports the constant from policy. One list to edit; gate/handler divergence becomes structurally impossible — the M1 amplifier is gone. person-api's copy stays: different process, different trust domain; C1's token protects the transport, not the action list, so its local check is defense-in-depth, not duplication of a shared contract.

### D3 — The HIGH-risk row consults the declared table

`policy.py:66` becomes a risk-class lookup against `_ACTION_RISK` instead of `action == "reset_pool"`. Any action declared HIGH in the table routes to APPROVAL_REQUIRED automatically. The table is the contract; the row text in the spec follows it.

### D4 — The threshold validator fails boot; it does not clamp

A pydantic-settings validator on `CONFIDENCE_AUTO_THRESHOLD`: values ≤ 0.5 raise at config load and the service refuses to start, with an error message naming the invariant. The math: any halved confidence is ≤ 0.5, so threshold > 0.5 guarantees halving always demotes below threshold. **Alternative considered:** clamp to 0.5 + ε — rejected; a silently clamped knob hides misconfiguration, a boot failure names it. certify.py's override of 1.1 (forcing the approval path) is unaffected.

### D5 — Contain, do not promise

The never-5xx claim stays true exactly where it was always true: bad input → 4xx, LLM failure → 200 fallback. What changes: unexpected internal faults (node crash, store fault) are caught by an app-level exception handler — the traceback is logged server-side, the caller receives a structured JSON 500 with a stable body (generic detail + request id; no internals leak). Contained and observable beats an impossible promise. On the wrapper side, `llm/client.py` validates element types before field access: a `choices` element that is not a dict, or a `message` that is not a dict, raises `LLMUnavailable` (reason `llm_unavailable`) — the module's "never transport/parse/index errors to callers" docstring becomes structurally true.

```mermaid
flowchart TD
  GATE["Policy gate<br/>inserts operation PENDING<br/>(nodes.py:488)"] --> EXEC["execute_remediation"]
  EXEC -->|"pre-write refusal<br/>(whitelist / approval / TTL)"| SETTLE1["Guarded settle<br/>PENDING → REJECTED / EXPIRED<br/>(terminal, no reconcile)"]
  EXEC -->|"write-ahead EXECUTING →<br/>handler timeout"| UNKNOWN["Settle UNKNOWN<br/>(reconcile queue — unchanged)"]
  EXEC -->|"write-ahead → handler error"| FAILED["Settle FAILED<br/>(unchanged)"]
  EXEC -->|"success"| SUCCEEDED["Settle SUCCEEDED"]
  SETTLE1 --> LEDGER["Ledger: zero PENDING<br/>after every completed analysis"]
  UNKNOWN --> LEDGER
  FAILED --> LEDGER
  SUCCEEDED --> LEDGER
```

## Risks / Trade-offs

- **Boot failure on threshold ≤ 0.5** could break a deployment that deliberately set it low — that is the point: such a configuration silently weakens the safety gate. The error message names the invariant so the fix is obvious.
- **One extra guarded UPDATE per failed execution** — negligible; failures are rare and the write is a single conditional statement.
- **Structured 500 bodies must not leak internals** — the body carries a generic detail plus request id only; the traceback stays in the log. A test asserts the response text contains no traceback markers.
- **M1's unverified neighbor** (the Postgres btree-entry limit on the dedup index over unbounded `root_cause`) is M5's territory (v6), not carried here.

## Migration Plan

No schema change, no migration. Deploy = restart with new code. Pre-existing orphaned PENDING rows in a dev database (if any accumulated) are not auto-cleaned: clearing them is destructive SQL and operator-owned; the fix is preventive, and a one-line manual `UPDATE ... SET status='REJECTED'` for known orphans is documented in the change log if needed.

## Open Questions

None — the settle vocabulary (D1) is resolved by statuses that already exist and are already terminal.

## Testing strategy

- **Settle-on-failure (M1):** unit test per pre-write ToolError path — after the degraded return, zero PENDING rows remain for that thread and the row's status is REJECTED/EXPIRED; the settle is a no-op when the row is absent; post-write timeout still settles UNKNOWN (regression guard).
- **Single whitelist (M1 amplifier):** a test asserts the handler's whitelist *is* the policy constant (same object), and both accept exactly the same action set.
- **Table-driven risk (M2):** a fake second HIGH-risk action in the whitelist routes to APPROVAL_REQUIRED, never AUTO.
- **Validator (M3):** threshold 0.4 and 0.5 refuse boot; 0.6 and 1.1 boot.
- **Wrapper element types (M6):** `{"choices": ["oops"]}` and `{"choices": [{"message": "oops"}]}` each produce the 200 fallback via `LLMUnavailable` — never `AttributeError`, never a 5xx.
- **Containment (M6):** inject a failing `StructuredLLM` stub through the graph factory's constructor seam — the protocol-injection seam the no-mock rule sanctions (main spec, live-integration-tests: unit suites inject doubles "only via protocol injection (a constructor-argument stub such as a `StructuredLLM` passed to the graph factory), never `unittest.mock.patch` of internals") — raising an exception class outside the `LLMUnavailable` surface, which nodes do not map (they catch `LLMUnavailable`, not `Exception`): the fault sails through the real graph to the app-level handler → 500 with a structured JSON body, no `Traceback` in the response text, traceback present in the server log; analyze's 4xx-on-bad-input and 200-on-LLM-failure behavior unchanged. No monkeypatching: the stub is a constructor argument, the graph and handler run for real.
- Full battery: `uv run pytest` from `services/aiops-sentinel`, then `uv run python scripts/run_all_tests.py` exit 0.