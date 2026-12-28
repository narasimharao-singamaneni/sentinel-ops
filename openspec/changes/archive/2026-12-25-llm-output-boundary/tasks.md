# Tasks

## 1. Fix 1 — Raw-completion JSON extraction (`llm/client.py`)

- [x] 1.1 Remove the `response_format` block from `payload_base` (lines 75–86) so requests are plain chat completions; verify by asserting in a new loopback test that the received request payload carries no `response_format` key
- [x] 1.2 Add module-level pure function `_extract_json(text: str) -> str`: strip ```json/bare ``` fences (DOTALL), scan for first `{`, `json.JSONDecoder().raw_decode`, advance to next `{` on failure, raise `json.JSONDecodeError` when nothing complete decodes; verify with unit tests covering: fenced JSON, bare JSON, prose-wrapped JSON, `{` in prose before the real object, multiple JSON blocks (first complete object wins, never a greedy span), truncated JSON, garbage with no braces
- [x] 1.3 Wire extraction into `complete_structured`: `schema.model_validate_json(_extract_json(content))` inside the existing try so extraction failure flows through the existing `(ValidationError, json.JSONDecodeError)` catch → repair retry → `LLMUnavailable("validation_failed")`; verify with loopback tests: garbage-then-valid (retry succeeds), garbage-then-garbage (raises `validation_failed`, exactly one retry — request count 2), and that `_call` remains the sole HTTP touchpoint (no other code parses HTTP responses)
- [x] 1.4 Rewrite the module docstring (lines 1–13): withdraw the protocol-level structured-output guarantee, name the reason (omlx constrained decoding degenerates on real-size prompts), point at `tmp/repro_llm2.py` evidence and the change; verify the docstring no longer promises `response_format` and the never-5xx/M9 claims still hold
- [x] 1.5 Update the stale `test_state.py:121` docstring describing the strict-schema assumption; verify `uv run python scripts/run_all_tests.py` passes with the new `tests/test_llm_client.py` in place
- [x] 1.6 Deliver the target schema in band (D5, apply-phase finding): prepend a system message to the conversation carrying the instruction + `schema.model_json_schema()` serialized, so the request is never shape-blind; the schema rides through the repair retry at position zero. Verify with loopback tests: request `messages[0]` is the schema message (contains the schema's required fields), caller messages follow unchanged, and the schema message persists into the repair conversation; then verify via the logging-proxy CLI repro that the FIRST attempt parses (one exchange per analyze, correct shape) — the two live e2e tests must pass

## 2. Fix 2 — Placeholder guards (`graph/state.py`)

- [x] 2.1 Add `@field_validator("root_cause", "reasoning")` on `LLMRCAOutput` rejecting `""`, whitespace-only, and literal `"..."` after strip — no length or content heuristics; verify with tests in `test_state.py`: each rejected form raises `ValidationError`, a short-but-real RCA (e.g. 15 chars) and a sentence containing dots pass, and a degenerate first response triggers the repair retry end-to-end (guard fires without new client plumbing)

## 3. Gate — Full suite

- [x] 3.1 Run `uv run python scripts/run_all_tests.py`; verify all tests pass including the 291 sentinel tests — if any `test_api_contract.py` loopback test fails, fix the test's payload assertion (canned bare JSON must still parse), never revert the client

## 4. Fix 3 — Live probe (`scripts/check_llm.py`)

- [x] 4.1 Write the probe per design D3: `get_settings()` → read-only open of `state/sentinel.sqlite` (`mode=ro`) → select one `doc_id LIKE '%pool_exhaustion%'` chunk from `rag_chunks` → build production-shaped messages (`_SYSTEM_PROMPT` + fixed synthetic 503 incident JSON + that chunk) → real `QwenStructuredLLM.complete_structured(LLMRCAOutput, ...)` → real `validate_citations` on the output → assert ≥1 chunk citation `verified=True`; no mocks, no flags, no state mutation
- [x] 4.2 Implement the 4-way exit contract (0 healthy / 1 degenerate-or-invalid output / 2 server unreachable-timeout / 3 environment error) with printed diagnostics per status; verify live: exit 0 with the stack up and omlx serving, exit 2 with the LLM server stopped, exit 3 with a missing/empty index (temp copy), and exit 1 when pointed at a stub server returning `"..."` — the 1-vs-2 distinction is the acceptance criterion

## 5. Fix 4 — Documentation

- [x] 5.1 Update `docs/dev/architecture.md`: all five `json_schema strict` references (lines 120, 206, 378, 751, 1093) to describe raw-completion extraction; rewrite the D7 risk cell to record the lesson (assumption verified at a prompt size that didn't trigger the degeneracy); verify `grep -n "json_schema" docs/dev/architecture.md` returns no stale protocol-guarantee claims
- [x] 5.2 Add `scripts/check_llm.py` to `USER_GUIDE.md` in three spots: §1 prerequisites (run before demo/recording), §7 near the `preflight` command (line 227), and the §12 troubleshooting table (degenerate-output row: probe exit 1 → boundary failure, exit 2 → server down); verify the documented exit codes match the script's `--help`/printed contract

## 6. Integration proof

- [x] 6.1 Live Scenario B end-to-end: `scripts/demo_reset.sh` → `scripts/launch_sentinel_ops.sh` → pool-exhaustion flood per USER_GUIDE §5 → dashboard must show `reset_pool` → APPROVAL_REQUIRED → approve → EXECUTED, with ROI computed from the runbook's declared `manual_triage_base_minutes: 45` (not the 180-min fallback); capture the dashboard + terminal evidence for the recording plan

## 7. Pre-commit review fixes (2026-12-25)

- [x] 7.1 (M1) Cap `root_cause` with `max_length=2000` — the same shape mechanism `reasoning` already had — closing the observed schema-valid repetition-loop degeneracy; tests pin loop rejection and the cap boundary (2000 chars passes, 2001 fails); design D2 + spec delta amended to record shape-caps-in-scope
- [x] 7.2 (M2) Log a warning on repair-retry exhaustion — attempt count, last validation error, 500-char content excerpt — before raising `LLMUnavailable("validation_failed")`; test pins the log record via `caplog`
- [x] 7.3 (m1) Probe: wrap sentinel imports and `main()` — unhandled crashes exit 3 (environment), never 1 (degenerate output); verified live with a simulated crash
- [x] 7.4 (m2) Probe prints both the raw and post-validation confidence (citation drops halve the latter; the raw number alone disagreed with the approval row)
- [x] 7.5 (m3) Probe: extract module-level `build_probe_messages`; new `tests/test_check_llm_probe.py` pins the probe's message list byte-for-byte against `nodes._build_messages` output — prompt drift breaks a test, not a silent run against a stale shape
- [x] 7.6 (m4) Log the transport/shape failure family in `_call` before raising — timeout (endpoint + duration), HTTPError/OSError/ValueError (exception class + message + URL), and each shape guard (which guard fired); `from None` still drops the chain but the log names the cause. Pinned by 5 parametrized loopback tests (raw-envelope queue on the scripted server) + the connect-refused caplog assertion
- [x] 7.7 (m5) Probe degenerate-output message derives the attempt count from `settings.LLM_REPAIR_RETRIES + 1` instead of hardcoding "twice"

## Workflow follow-up

- Commit 1 (user approval required, single-line message): `fix: LLM output boundary — withdraw response_format, extract raw JSON, deliver schema in band` (groups 1–3 + 7.1–7.2 + 7.6)
- Commit 2: `feat: add live LLM output probe for pre-release validation` (group 4 + 7.3–7.5 + 7.7, incl. `tests/test_check_llm_probe.py`)
- Commit 3: `docs: record structured-output constraint withdrawal and probe` (group 5)
- Push `main` only on explicit approval (carries `e91352b`, `5095a50`, and the three new commits)
- Rollback path if needed: `git revert` of commit 1 restores `response_format` behavior; commits 2–3 are independent
- After live proof (6.1) passes: archive via `openspec-archive-change`; the deferred ROI fallback-label fix gets its own change with the trigger recorded in this proposal
