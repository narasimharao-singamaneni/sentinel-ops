# Proposal

Part of the v2+v3 code-review remediation series (C1 + M1–M9). This change carries **execution integrity**: M1 (immortal PENDING operations), M2 (hardcoded `reset_pool` risk), M3 (unvalidated auto-threshold), M6 (the false never-5xx claim and the unguarded LLM element access). Sentinel-only footprint — no openwindow, person-api, or schema changes. Commits are user-owned: the operator commits after implementation and testing; the agent never runs `git commit`/`git push`.

## Why

**M1 — the execution ledger diverges permanently, with no reconciliation path.** The gate inserts the operation row as PENDING before any decision exists (`graph/nodes.py:488`, insert-if-absent on thread_id). Several failure paths return degraded without finalizing the row: `execute_remediation` raising (mcp 2.3.0 propagates handler exceptions through `call_tool` — verified), and every pre-write-ahead `ToolError` in `tools/handlers.py:394-492` (action not whitelisted, approval mismatch at :428, TTL expiry at :486-487). Nothing cleans these up: `prune_operations` deletes only settled rows (`store/operations.py:430-445`), `sweep_crash_window` sweeps EXECUTING/STARTED only (:285-309), and the reconcile queue polls UNKNOWN only. An orphaned PENDING is immortal — the approval side says decided, the operation side says PENDING forever, and the table grows without bound. Amplifier: sentinel keeps **two** whitelists (`policy._ACTION_WHITELIST` at policy.py:38-42 vs `handlers._REMEDIATION_WHITELIST` at handlers.py:80); if they ever diverge, the gate creates an operation for an action the handler will refuse — a guaranteed orphan on every occurrence.

**M2 — the safety invariant is a string comparison that expires without warning.** `policy.py:66` checks `action == "reset_pool"` instead of reading the declared `_ACTION_RISK` table the module already maintains. The day someone adds a second high-risk action to the whitelist, it becomes silently AUTO-eligible — whitelisted + confidence ≥ threshold + ≥1 verified citation → executes inline, no human.

**M3 — a safety-gate knob with a documented invariant and no enforcement.** `config.py:46` accepts any float for `CONFIDENCE_AUTO_THRESHOLD`. The halving invariant (partial citation failure halves effective confidence such that a below-threshold RCA can't be rescued) holds only for threshold > 0.5. The default 0.6 is safe; set it to 0.4 and partially-failed citations reach AUTO execution.

**M6 — the "never-5xx" claim is false in two places.** `api.py` has no exception handler or middleware; `graph.ainvoke` at :687 and the resume at :1109 are unwrapped — any node crash (store fault, unexpected bug) becomes a raw 500 traceback, contradicting the comment at :1271-1272. And `llm/client.py:139-140` accesses `choices[0].get("message")` outside the try block (ends :133) with no element-type guard — a server returning `{"choices": ["oops"]}` or a truthy non-dict `message` raises raw `AttributeError`, past the wrapper whose docstring claims "every failure mode maps to LLMUnavailable". Nodes map `LLMUnavailable` to fallback; `AttributeError` sails through toward a 5xx — the exact class this module exists to eradicate.

## What Changes

- Sentinel settles the operation row on **every** handler failure path: pre-write refusals settle REJECTED (whitelist/approval mismatch) or EXPIRED (TTL lapse) — both already terminal statuses the handler treats as terminal-never-resurrected (`operations.py:44`, `handlers.py:470`); the handler was never invoked, so there is no side-effect ambiguity and UNKNOWN would be a lie. Post-write paths are unchanged (timeout → UNKNOWN for reconciliation, handler error → FAILED).
- Collapse the two sentinel whitelists into one imported constant owned by policy; handlers imports it. Divergence becomes structurally impossible. person-api's copy stays — separate process, separate trust domain, defense-in-depth.
- The policy gate's HIGH-risk row consults the declared `_ACTION_RISK` table instead of hardcoding `reset_pool`.
- Config validator: `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` must be > 0.5; the service refuses to boot otherwise (fail-fast names the misconfiguration; a silent clamp would hide it).
- App-level exception handler: unexpected internal faults return a structured JSON 500 (stable detail + request id), traceback logged server-side, never returned to the caller. The never-5xx guarantee remains true for bad input and LLM failure; internal faults are contained and observable, not impossible.
- The LLM wrapper validates response element types: a non-dict `choices` element or non-dict `message` raises `LLMUnavailable` (reason `llm_unavailable`) — never `AttributeError`.

## Capabilities

### Modified Capabilities

- `rca-pipeline`:
  - **Policy gate** — table-driven HIGH-risk row; threshold validator enforcement
  - **Durable operation records** — settle-on-every-failure-path; single whitelist constant
  - **Sentinel analyze endpoint** — contained fault surface (structured JSON 500, no tracebacks)
  - **Structured LLM wrapper** — element-type validation at the wrapper boundary

## Impact

- Code: `services/aiops-sentinel` only — `policy.py`, `tools/handlers.py`, `graph/nodes.py` (none expected), `api.py`, `llm/client.py`, `config.py`, `store/operations.py` (helper use only, no schema change).
- No migration, no new statuses, no config-file changes required for correct setups (the validator only bites on threshold ≤ 0.5, which is a broken configuration).
- Behavior change: operations that previously orphaned as immortal PENDING now settle terminal; a threshold ≤ 0.5 fails boot with a message naming the invariant.
- Stacking: independent of v4/v6/v7/v8 — v5's footprint is sentinel-only and shares no files with those changes.