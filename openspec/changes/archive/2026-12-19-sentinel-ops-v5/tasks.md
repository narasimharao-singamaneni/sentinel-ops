# Tasks

## 1. Ledger settles on every failure path (M1)

- [x] 1.1 Add a guarded pre-write settle helper in `tools/handlers.py`: a conditional UPDATE settling the operation `PENDING → REJECTED` (action not whitelisted, approval mismatch) or `PENDING → EXPIRED` (approval TTL lapse), keyed by thread_id, no-op when the row is absent or not PENDING; call it on every pre-write ToolError return path (`handlers.py:394-492`) before returning degraded; post-write paths (`:494-606`) unchanged; verify: unit tests — each pre-write refusal leaves zero PENDING rows for that thread with the row terminal, a settle with no row is a no-op, and post-write timeout still settles UNKNOWN (uv run pytest from services/aiops-sentinel)

## 2. One whitelist (M1 amplifier)

- [x] 2.1 Delete `handlers._REMEDIATION_WHITELIST`; import the whitelist from policy (policy.py owns `_ACTION_RISK` and the whitelist as the single source); verify: a test asserts the handler's whitelist is policy's constant (same object) and both accept exactly the same action set (uv run pytest from services/aiops-sentinel)

## 3. Policy honesty (M2, M3)

- [x] 3.1 Replace `policy.py:66`'s `action == "reset_pool"` hardcode with a risk-class lookup against the declared `_ACTION_RISK` table — any HIGH-risk action routes to APPROVAL_REQUIRED; verify: a test with a fake second HIGH-risk action in the whitelist routes to APPROVAL_REQUIRED, never AUTO (uv run pytest from services/aiops-sentinel)
- [x] 3.2 Add a config validator: `CONFIDENCE_AUTO_THRESHOLD` must be > 0.5 (the halving invariant — any halved confidence is ≤ 0.5), raising at config load with a message naming the invariant; verify: 0.4 and 0.5 refuse boot, 0.6 and 1.1 boot (certify.py's override unaffected) (uv run pytest from services/aiops-sentinel)

## 4. Contained exception surface (M6)

- [x] 4.1 Add an app-level exception handler in `api.py`: unexpected exceptions → structured JSON 500 (stable generic detail + request id), full traceback logged server-side, never in the response body; verify: a constructor-injected `StructuredLLM` stub raising a non-`LLMUnavailable` exception (the protocol-injection seam — no monkeypatch, per the no-mock rule in the live-integration-tests spec) drives the fault through the real graph to the handler → 500 JSON with no `Traceback` in the body, traceback present in the log, and analyze's 4xx-on-bad-input / 200-on-LLM-failure behavior unchanged (uv run pytest from services/aiops-sentinel)
- [x] 4.2 Guard element types in `llm/client.py`: validate `choices` elements and `message` as dicts before field access (lines :133-140 region); non-dict → raise `LLMUnavailable` (reason `llm_unavailable`); verify: `{"choices": ["oops"]}` and `{"choices": [{"message": "oops"}]}` each produce the 200 fallback via LLMUnavailable — never AttributeError, never a 5xx (uv run pytest from services/aiops-sentinel)

## 5. Integration

- [x] 5.1 Full battery green: `uv run pytest` from services/aiops-sentinel, then `uv run python scripts/run_all_tests.py` (exit 0); manual check: a refused execution (approval mismatch) leaves `GET /api/v1/operations?status=PENDING` empty for that thread; walkthrough recorded in this change's log.md

## Workflow follow-up

- Commits are user-owned: the operator commits this change after implementation and the full battery are green (the agent never runs `git commit`/`git push`). Archive `sentinel-ops-v5` only on explicit operator instruction. v5 is independent of v4/v6/v7/v8 (sentinel-only footprint, no shared files) — implementation order among the four is free; one implementation session per change recommended.