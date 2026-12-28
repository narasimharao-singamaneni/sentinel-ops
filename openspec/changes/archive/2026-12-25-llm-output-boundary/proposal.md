# Proposal

## Why

The v2 rewrite (`a115267`) made every LLM call request `response_format: {"type": "json_schema", "strict": true}`, assuming the serving engine honors protocol-level constrained decoding. The reference server (`omlx-server`) does not: on real-size prompts its constrained-decoding path degenerates deterministically — string fields come back as `"..."` placeholders, or the model echoes the input payload. Live runs on 2026-12-25 (Scenarios A and B) both collapsed to MANUAL_REVIEW with "no citations" through this path. A five-variant replay matrix against the exact production prompt proves the trigger is the combination of a real-size prompt with any schema-constrained `response_format`: the identical prompt with the constraint removed produces a correct, verbatim-quoted `reset_pool` RCA. Every test layer was structurally blind to it (unit stubs bypass HTTP; contract tests return canned JSON; integration E2E absorbs `manual_review` as "the LLM's freedom"), and the pydantic schema validates shape, not content — `"..."` is a perfectly valid string. The safety chain worked exactly as designed (citation validation caught the placeholder, forced MANUAL_REVIEW, the dashboard told the truth); what was missing is a trustworthy output path and a behavioral gate that fails loudly before a human has to notice.

## What Changes

- **Raw-completion JSON extraction (sentinel, behavior change).** `QwenStructuredLLM.complete_structured` stops sending `response_format`; the payload becomes an unconstrained chat completion **with the target schema delivered in band** (a prepended system message carrying `schema.model_json_schema()` — without it the model never learns the expected shape and every call burns its first attempt; apply-phase evidence). A new pure extraction step between `_call` and pydantic validation strips markdown fences and returns the first *complete, valid* JSON object via `json.JSONDecoder().raw_decode` scanning — explicitly not v1's greedy `re.search(r"\{.*\}")` (v1's documented M9 bug). Pydantic validation of the extracted text is the sole structural guarantee. The failure contract is unchanged: extraction/parse failure → the existing repair-retry loop → exhausted → `LLMUnavailable("validation_failed")` → D7 fail-closed fallback. Never-5xx stays structural; `_call` remains the only code touching the HTTP response. The module docstring withdraws the protocol-level structured-output guarantee and records the reason.
- **Degenerate-output schema guards (sentinel, behavior change).** Narrow `@field_validator`s on `LLMRCAOutput.root_cause` and `.reasoning` reject empty/whitespace-only strings and the literal `"..."` placeholder. Because the guards live on the parse target, they wire into the existing repair-retry loop automatically — a degenerate model can no longer ride through as a "valid" RCA even on a constrained-decoding server. No length heuristics: `"..."` can never be legitimate; a short RCA can be.
- **Live LLM output probe (new script, `scripts/check_llm.py`).** A standalone, always-available behavioral gate: it exercises the real `QwenStructuredLLM.complete_structured` path against the configured endpoint with a fixed synthetic 503 incident and one real runbook chunk from the live RAG index, then asserts parseable non-placeholder output and ≥1 chunk citation passing the real `validate_citations`. No mocks, no bypass flags. Exit codes distinguish OK (0) from degenerate/invalid output (1) from server unreachable (2) from environment error (3), so it works as a release and pre-demo gate.
- **Documentation.** The withdrawn `response_format` constraint, the variant-matrix evidence, and the test-blindness analysis are recorded in `docs/dev/architecture.md` (all five `json_schema strict` references and the D7 row), and `scripts/check_llm.py` is added to `USER_GUIDE.md` (prerequisites, verification, troubleshooting).

**Explicitly deferred** (recorded with triggers, not built):
- ROI fallback mislabel — the "runbook knowledge base" label on the 180-min fallback base. Trigger to build: any recording or incident where the ROI panel shows that label without a verified chunk citation. Needs a source field on `RoiReport` + an openwindow template condition; touches two services, so it is a separate change.
- `omlx-server` constrained-decoding bug report/fix. Outside this repo; the client-side withdrawal makes sentinel immune either way.

## Capabilities

### New Capabilities

- None — the probe is a new *requirement* on existing behavior, not a new capability boundary.

### Modified Capabilities

- `rca-pipeline`: MODIFIED requirement "Structured LLM wrapper" — the protocol-level `response_format` guarantee is withdrawn and the target schema is delivered in band (prepended system message); the wrapper extracts the first complete JSON object from the unconstrained completion (fence-stripped, `raw_decode`-scanned), pydantic validation is the sole structural guarantee, placeholder `root_cause`/`reasoning` fail validation and trigger the repair retry, and retry exhaustion still raises `LLMUnavailable("validation_failed")` → D7 fail-closed fallback. ADDED requirement "Live LLM output probe" — the standalone gate described above, including its exit-code contract.

## Impact

- **Code:** `services/aiops-sentinel/aiops_sentinel/llm/client.py` (payload + extraction + docstring); `services/aiops-sentinel/aiops_sentinel/graph/state.py` (two field validators); new `services/aiops-sentinel/tests/test_llm_client.py`; `services/aiops-sentinel/tests/test_state.py` (validator tests + stale docstring); new `scripts/check_llm.py`.
- **Docs:** `docs/dev/architecture.md` (five `json_schema strict` references + D7 risk row); `USER_GUIDE.md` (three spots).
- **Untouched by decree:** `rag/index.py` (the probe *consumes* `validate_citations`, never modifies it), `policy.py`, `roi.py`, `graph/nodes.py` (the corroboration nudge `5095a50` stands), `integration/tests/e2e_helpers.py`, all `rag_*` tables, openwindow.
- **Operator-facing:** one new command (`uv run python scripts/check_llm.py`) with a documented exit-code contract; no new env vars, no new boot-failure modes, no API or wire-contract changes.
- **Risk:** the only behavior change sits on the RCA parse path — gated by the full suite plus a live Scenario B run (reset_pool → APPROVAL_REQUIRED → EXECUTED) before archive. Rollback is a single `git revert` of the client commit; nothing depends on the extraction step downstream.
- **Sequencing:** lands cleanly after the `nodes.py` prompt nudge (`5095a50`) and in parallel with the untracked `scripts/demo_reset.sh` handoff (no file overlap).
