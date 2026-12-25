# Implementation log — sentinel-ops-v5

Date: 2026-12-19. Scope: M1 + M2 + M3 + M6 (execution integrity) per settled
design decisions D1–D5. All work is uncommitted on `main` alongside the
v2–v8 remediation delta (HEAD `8022fa7`) — commits are user-owned and were
NOT made by the agent. No monkeypatching anywhere: every double is a
constructor-argument injection (protocol seams) or an out-of-band row edit on
the live stack for the task 5.1 manual check.

## Task 1.1 — Ledger settles on every pre-write refusal (M1, D1)

`services/aiops-sentinel/aiops_sentinel/tools/handlers.py`:

- New settle helper `_settle_pending_operation(db, thread_id, status)`: a
  single-statement conditional UPDATE — `WHERE thread_id = ? AND status =
  'PENDING'` — stamping `settled_at` via `utc_now_text()`. The guard makes
  absent-row and non-PENDING cases provable no-ops. Best-effort by design:
  a store fault logs a warning and never masks the original refusal
  `ToolError`.
- Wired before the raise on **every** pre-write refusal path: action not
  whitelisted → REJECTED; approval not found → REJECTED; approval not
  executable → REJECTED; action/target mismatch → REJECTED; operation row
  missing → REJECTED (no-op); live EXECUTING → REJECTED (no-op); terminal
  (REJECTED/EXPIRED/ACKNOWLEDGED) → REJECTED (no-op); UNKNOWN without a
  stored not_applied verdict → REJECTED (no-op); approval TTL lapse →
  EXPIRED. Post-write paths untouched (timeout → UNKNOWN, execution error →
  FAILED) — the crash-window class D14 designed for.

`tests/test_tools_execute.py`: settle assertions added to every refusal test
(zero PENDING rows for the thread, row terminal, `settled_at` stamped);
no-op-guard assertions on the EXECUTING/UNKNOWN/terminal paths; the
post-write timeout test carries an explicit v5 D1 regression guard (it still
settles UNKNOWN, never REJECTED). **26 passed.**

## Task 2.1 — One whitelist (M1 amplifier, D2)

- `handlers._REMEDIATION_WHITELIST` deleted; handlers now
  `from ..policy import _ACTION_WHITELIST` — policy is the single owner
  (person-api's independent copy stays, out of scope).
- The refusal message was reworded for the new world: `sorted()` join for a
  deterministic listing, and "no record written" dropped (the row may now
  settle REJECTED instead).

Tests: the whitelist refusal test renamed to
`test_execute_non_whitelisted_action_settles_row_rejected` (REJECTED +
`settled_at` + zero PENDING); new `test_handler_whitelist_is_the_policy_constant`
pins identity — the handler's whitelist IS policy's constant object, both
accept exactly the same action set, and the old handler-local constant is
gone.

## Task 3.1 — Risk-class lookup replaces the hardcode (M2, D3)

`services/aiops-sentinel/aiops_sentinel/policy.py` row 2: the
`action == "reset_pool"` hardcode became `risk == "high"` against the
declared `_ACTION_RISK` table — any HIGH-risk whitelisted action routes to
APPROVAL_REQUIRED. Reason reworded to
`f"{action} is high risk — approval required (D8)"`; verified no test asserts
the old string (test_roi.py constructs `PolicyDecision` state data directly).

Test: `test_any_high_risk_action_routes_to_approval_never_auto` registers a
fake second HIGH-risk whitelisted action (`purge_audit_log`, mutate-and-restore
of the policy module globals in `finally`), with confidence 0.95 and a
verified citation (a model_construct'd fake RCA) — routes to
APPROVAL_REQUIRED, never AUTO.

## Task 3.2 — The halving-invariant config validator (M3, D4)

`services/aiops-sentinel/aiops_sentinel/config.py`: pydantic-v2
`field_validator("CONFIDENCE_AUTO_THRESHOLD")` raises `ValueError` for
`v <= 0.5` at config load — the message names the halving invariant (citation
validation halves confidence per failed citation, so any halved confidence is
≤ 0.5; a threshold ≤ 0.5 could auto-execute a halved RCA). It REFUSES BOOT;
it never clamps — a silently clamped knob hides misconfiguration, a boot
failure names it. certify's `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` override
(> 0.5) is unaffected and pinned by test.

New `tests/test_config.py`: 0.4 and 0.5 refuse boot (direct
`Settings(CONFIDENCE_AUTO_THRESHOLD=...)` — init kwargs match field names
regardless of the `SENTINEL_` env_prefix — and via the production env-var
path); 0.6 and 1.1 boot; the default (0.6) boots. **test_policy.py +
test_config.py: 17 passed.**

## Task 4.1 — App-level containment handler (M6, D5)

`services/aiops-sentinel/aiops_sentinel/api.py`:
`@app.exception_handler(Exception)` returns a structured JSON 500 —
`{"detail": "internal error — see server log", "request_id": <uuid4 hex>}` —
with the full traceback logged server-side (logger `aiops_sentinel.api`,
`exc_info=exc`). The never-5xx claim stays true exactly where it was always
true: FastAPI's own HTTPException/RequestValidationError handlers take
precedence (bad input → 4xx, the containment handler never sees them), and
LLM failure → 200 fallback (the graph maps `LLMUnavailable`). Unexpected
internal faults are now contained and observable instead of leaking raw
tracebacks. Starlette's ServerErrorMiddleware re-raises after sending the
response by design (the server observes the fault) — production behavior
unchanged.

Tests (`tests/test_api_contract.py`):

- `test_unhandled_graph_fault_is_a_contained_structured_500`: a
  `StubLLM(raises=RuntimeError(...))` — constructor-injected through the
  `compile_graph` seam, no monkeypatch — drives a fault OUTSIDE the
  `LLMUnavailable` surface the nodes map (diagnose_rca catches only
  `LLMUnavailable`) through the REAL graph to the handler. The test client
  opts out of exception propagation (`httpx.ASGITransport(...,
  raise_app_exceptions=False)`) because ServerErrorMiddleware always
  re-raises — the same wire a real uvicorn-served caller sees. Asserts: 500,
  body is exactly `{detail, request_id}`, no `Traceback`/`RuntimeError` in
  the response text, traceback + fault message in caplog.
- `test_analyze_4xx_and_200_postures_unchanged_by_the_handler`: malformed
  JSON still answers 422 (FastAPI's handler), never the containment body —
  the 4xx side of the unchanged posture. **Both passed.**

## Task 4.2 — LLM client element-type guards (M6)

`services/aiops-sentinel/aiops_sentinel/llm/client.py` `_call`: element
types are validated BEFORE field access — a `choices` that is not a list (or
is empty), a `choices[0]` that is not a dict, or a `message` that is not a
dict all raise `LLMUnavailable("llm_unavailable")`, never
AttributeError/IndexError. The module's "never transport/parse/index errors
to callers" docstring becomes structurally true.

Tests: `_pathology_body` in `tests/test_api_contract.py` gained two modes —
`{"choices": ["oops"]}` (element not a dict) and
`{"choices": [{"message": "oops"}]}` (message not a dict) — added to the
real-loopback never-5xx harness; each rides the 200 fallback with
`fallback_reason == "llm_unavailable"`. **Never-5xx selection: 3 passed.**

## Task 5.1 — Full battery + manual check

`openspec validate sentinel-ops-v5`: **valid**. Four baseline warnings about
MODIFIED-requirement text length (>500 chars) — the accepted baseline, left
as-is.

Battery under `caffeinate -i` (sleep produced wall-clock artifacts in v4),
`uv run python scripts/run_all_tests.py` from repo root, dev stack stopped:

| Suite          | Result                         |
| -------------- | ------------------------------ |
| person-api     | 113 passed (46.2s)             |
| aiops-sentinel | 271 passed (4.3s)              |
| openwindow     | 121 passed (0.3s)              |
| chaos          | 15 passed, 2 skipped (36.1s)   |
| integration    | 17 passed (98.4s)              |

**5/5 suites passed in 187.9s, exit 0.** The 2 chaos skips are the gated
live-scenario tests (stack intentionally down for the battery). The
integration suite spawned and tore down its own stack; ports verified free.
No flakes required a retry on this run.

Manual check (live stack via `scripts/launch_sentinel_ops.sh` with
`SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` so every whitelisted action pauses;
control token by inheritance, never on disk):

1. POST `/api/v1/analyze` (pool-exhaustion reporter shape) paused at
   APPROVAL_REQUIRED on the first attempt — thread
   `incident-422be9a7ff032b7a-b75e3ee1`, action `reset_pool`, confidence
   0.85.
2. Tampered the synthetic approval row out-of-band (state DB): action
   `reset_pool` → `flush_cache` (target untouched), so the row no longer
   covers the invocation the graph state carries.
3. POST `/api/v1/execute` approved=true → claim landed, gate verified the
   row, the execute node invoked the handler → action/target mismatch
   refusal → **D1 settle fired before the ToolError**. The endpoint answered
   200 `status=REJECTED`, `operation_status=REJECTED`.
4. `GET /api/v1/operations?status=PENDING` → **no row for the thread**;
   out-of-band the operations row reads `status=REJECTED`,
   `settled_at=2026-12-19T15:48:02.758Z`.

Stack stopped afterwards (`scripts/kill_sentinel_ops.sh`; ports free).

## Discrepancies and resolutions

1. **D1's settle table names three refusals; tasks.md 1.1 says "every
   pre-write ToolError return path."** Design D1's table lists not-whitelisted,
   approval mismatch, and TTL lapse; the task text is broader (all paths in
   the `:394-492` region). Resolution (code-side, minimal): the guarded
   settle runs on ALL pre-write refusal paths — REJECTED for refusals,
   EXPIRED for TTL lapse. The `WHERE status='PENDING'` guard makes the
   row-less and non-PENDING paths provable no-ops, which the tests pin
   explicitly, so the broader wiring cannot change any outcome the design
   enumerated.
2. **Containment test transport.** Starlette's ServerErrorMiddleware always
   re-raises after dispatching the handler's response, so a default test
   client (`raise_app_exceptions=True`) would surface the re-raise instead
   of the response. Resolution: the containment test uses its own
   `httpx.ASGITransport(app=..., raise_app_exceptions=False)` — the same wire
   a real uvicorn-served caller sees — and wires `app.state.db`/`settings`
   itself (the `api_client` fixture's state wiring rides its own transport).
3. **`seed_operation` returns op_id, not thread_id** (store helper contract).
   One draft test asserted against the wrong value; fixed by using
   `DEFAULT_THREAD` explicitly. Artifact text unaffected.
4. **Manual-check mismatch trigger.** Under normal operation the approval
   row's action always equals the graph state's `dry_run_action`, so a
   mismatch is unreachable through the API alone. The manual check creates
   one deterministically with an out-of-band row edit between analyze and
   execute — a deliberate, documented manipulation, not a code change.

## Not done (by design)

- No `git commit`/`git push` — commits are user-owned.
- Change NOT archived — archive only on explicit operator instruction.
- v6/v8 openwindow work untouched; v4's landed auth work and v7's files not
  reverted (v5 is a sentinel-only footprint).