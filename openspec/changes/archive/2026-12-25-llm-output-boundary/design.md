# Design

## Context

Motivation and evidence live in `proposal.md` (Why) and are summarized here only where they constrain the design.

**Observed failure (2026-12-25, live Scenarios A + B):** the RCA path sent `response_format: {"type": "json_schema", "strict": true}` to `omlx-server`. Constrained decoding degenerated on the real-size prompt: `root_cause`/`quote`/`reasoning` came back as `"..."` placeholders. The citation validator correctly dropped the placeholder quote, halved confidence, and `diagnose_rca` correctly forced MANUAL_REVIEW (D8 row 4). Downstream, the ROI panel silently used the 180-min fallback base and mislabeled it "runbook knowledge base".

**Variant matrix (replayed against tonight's exact checkpoint-thread prompts, `tmp/repro_llm2.py`, read-only):**

| Variant | Configuration | Result |
|---|---|---|
| A | production call (new prompt + strict schema) | `"..."` placeholders — deterministic |
| C | OLD (pre-nudge) prompt + strict schema | same garbage, echoes prompt words |
| E | `strict: false` | same garbage |
| F | `json_object` mode, full payload | model echoes the input JSON back |
| D | trivial prompt + same schema | works — the trigger needs a real-size prompt |
| B | full prompt, NO `response_format` | **correct RCA**: right root cause, verbatim quote, `reset_pool`, conf 0.72 |

**Historical correlation:** v1 (tag `8022fa7`) sent no `response_format` — it extracted JSON from raw text (`app/core/llm.py`, `_extract_json`). All 16 GOOD historical runs predate v2; the degenerate incidents (#9/#13/#21) share tonight's signature. `docs/dev/architecture.md:1093` records the D7 assumption as "Strict-mode support verified on the reference model only" — the verification passed because it did not exercise a real-size prompt under the constraint (variant D works; variant A does not).

**Test-blindness map (why nothing caught it):**

| Layer | Blind spot |
|---|---|
| Unit tests | `StubLLM` bypasses HTTP and the protocol layer |
| Contract tests | loopback server returns canned JSON — never exercises real constrained decoding |
| Integration E2E | `e2e_helpers.py` deliberately absorbs `manual_review`/fallback as "the LLM's freedom" — degenerate output is indistinguishable from a legitimate decision |
| Pydantic strict schema | validates shape, not content — `"..."` is a valid string |
| Startup preflight (`llm/preflight.py`) | checks the model *exists*, not that it *behaves* |

**Current code shape:** `QwenStructuredLLM.complete_structured` (`llm/client.py`) builds `payload_base` with `response_format` (lines 75–86), loops `attempts = 1 + LLM_REPAIR_RETRIES` times, validates with `schema.model_validate_json(content)` (line 95), catches `(ValidationError, json.JSONDecodeError)`, feeds errors back for one repair retry, then raises `LLMUnavailable("validation_failed")`. `_call` (lines 115–154) is the sole HTTP touchpoint with the H2 empty-choices guard. `LLMRCAOutput` (`graph/state.py:76–90`) is the strict parse target with server-owned fields deliberately absent (D7). `validate_citations` (`rag/index.py:681–724`) reads chunk bodies directly from `rag_chunks` and drops+halves per bad citation.

**Apply-phase finding (2026-12-25, during implementation):** D1+D2 as first implemented were measurably insufficient. The full integration suite failed both live-LLM e2e tests (`test_e2e_approve`, `test_e2e_pool_exhaustion`) while the same tests passed on the unmodified baseline. A transparent logging proxy (`tmp/llm_proxy.py`, capture in `tmp/llm_capture.jsonl`) around a CLI `analyze` run captured the raw exchanges: **every** RCA burned its first attempt on a coherent-but-wrong schema — the model echoed the incident structure back (`incident_fingerprint`, nested `root_cause` object, `ruled_out`) because with `response_format` withdrawn, *nothing in the conversation tells the model the expected shape*. The system prompt says "matches the provided schema exactly," but the schema was only ever provided by the protocol constraint. The repair turn (which feeds pydantic errors back) is the only place the shape surfaces — so 100% of calls ran repair-dependent, doubling latency (~9s per extra generation) and making output quality ride on the second turn, where the e2e runs observed schema-valid-but-degenerate repetitions and empty citation lists slipping through the narrow placeholder guards. Variant B's "correct RCA" was prompt-specific luck under greedy decoding, not a general property of unconstrained mode. Conclusion: withdrawing the constraint requires delivering the schema in band (D5).

## Goals / Non-Goals

**Goals:**
- Restore a trustworthy RCA output path against the *actual* serving engine, always-on — no demo-only or engine-specific switches.
- Make degenerate output structurally impossible to ride through as a valid RCA (guards + retry + fail-closed fallback).
- Add a behavioral gate that fails loudly *before* a human has to notice on a dashboard card.
- Record the withdrawn guarantee and its evidence so nobody "helpfully" re-adds `response_format`.

**Non-Goals:**
- Fixing or working around `omlx-server` itself (outside the repo; deferred, immune either way).
- The ROI fallback mislabel fix (deferred — needs a `RoiReport` source field + openwindow template change; trigger recorded in the proposal).
- Changing `validate_citations` semantics, `policy.py`, the whitelist, the corpus, or `e2e_helpers.py`'s absorption posture.
- Policing RCA *content* quality beyond placeholders (a wrong-but-real diagnosis is a policy/RCA problem, not a boundary problem).

## Decisions

### D1 — Withdraw `response_format`; extract JSON from raw completions

Remove the `response_format` block from `payload_base`; the request becomes a plain chat completion. Variant B is the proof this mode works on the actual server; variant A/C/E/F prove the constrained modes are the failure, and the failure is deterministic (temperature 0), so this is not a gamble on model mood. **Superseded in part by D5:** variant B succeeded because that particular prompt let the model guess the shape — the apply-phase repro proved unconstrained mode without in-band schema delivery fails the first attempt systematically. Withdrawal only works paired with in-band schema delivery.

**Extraction placement:** a new module-level pure function `_extract_json(text: str) -> str` in `llm/client.py`, applied between `_call` and `schema.model_validate_json(...)`:

1. Strip markdown code fences (```` ```json ```` and bare ```` ``` ````, DOTALL).
2. Scan for the first `{`; try `json.JSONDecoder().raw_decode(text, i)`.
3. On `JSONDecodeError` at position `i`, advance to the next `{` and retry; no `{` left (or nothing decodable) → raise `json.JSONDecodeError` — which lands in the *existing* catch at line 96, so repair-retry and `LLMUnavailable("validation_failed")` behavior is unchanged.

**Alternatives considered:**
- *v1's greedy `re.search(r"\{.*\}")`* — rejected: it is v1's documented M9 bug (spans multiple JSON blocks into one unparseable mess). `raw_decode` is non-greedy by construction and understands nesting/strings.
- *`json_object` response mode* — rejected: variant F shows the server misbehaves there too (echoes input).
- *Fixing the server first* — rejected: external repo, unknown timeline; the client-side withdrawal restores full functionality today and pydantic keeps the structural guarantee. If the server is ever fixed, dropping `response_format` back on is a one-block revert.

**Contract invariants preserved:** `_call` remains the only code touching HTTP; `LLMUnavailable` stays the wrapper's only exception with the same three reasons; never-5xx stays structural. The diff is intentionally small — the retry loop, guards, and fallback mapping are untouched.

### D2 — Placeholder guards on `LLMRCAOutput`, not on the client

Two `@field_validator`s (`root_cause`, `reasoning`) rejecting `""`, whitespace-only, and the literal `"..."` after strip.

**Why on the schema:** the validators live on the parse target, so they wire into the existing repair-retry automatically — zero new plumbing, and they fire regardless of *which* server mode produced the content (constrained or raw). A client-side check would only see post-parse strings and duplicate the retry logic.

**Why so narrow:** `"..."` can never be legitimate RCA content; a 15-char root cause can be. Length thresholds, stopword checks, or "looks like ellipsis" heuristics would start policing legitimate output — that's RCA quality, not boundary reliability. The guards exist to make the *observed* failure mode unrepresentable, nothing more.

**Shape caps are in scope; content heuristics are not (review M1, 2026-12-25):** the e2e regression ALSO exhibited a *schema-valid* degeneracy — a repetition loop in `root_cause` ("database query timeout ... — " ×20) that sailed through the placeholder validator and would have ridden through as a "valid" RCA to the dashboard and approval queue. `reasoning` already carried `max_length=2000` (a shape constraint that fails validation and fires the repair retry); `root_cause` did not. Adding the identical cap closes the only observed degeneracy the guards missed. This does not contradict "Why so narrow" above: the cap is a SHAPE boundary (a 2000-char "root cause" is not one), never a content judgment — it inspects nothing about what the text says.

**Alternatives considered:** a client-level post-parse check (rejected — see above); extending the guard to `LLMCitation.quote` (rejected for now — placeholder quotes are already caught downstream by `validate_citations`, which drops + halves + forces MANUAL_REVIEW; adding it would widen the guard surface without a new failure class. Recorded as an open question).

### D3 — Probe as a standalone script with a 4-way exit contract

`scripts/check_llm.py`, following existing script conventions (`certify.py`/`demo_reset.sh`: `sys.path.insert`, `uv run`, no framework).

**Flow:** `get_settings()` → open `state/sentinel.sqlite` **read-only** (`mode=ro` — the probe must not mutate state) → select one chunk with `doc_id LIKE '%pool_exhaustion%'` from `rag_chunks` → build the exact production message shape (`_SYSTEM_PROMPT` + incident JSON + that one chunk, via the same `_build_messages`-equivalent structure) → real `QwenStructuredLLM.complete_structured(LLMRCAOutput, ...)` → run the real `validate_citations` on the output's citations against the same connection → assert ≥1 chunk citation `verified=True`.

**Exit codes:** 0 healthy · 1 degenerate/invalid output (server up, boundary failed — prints raw excerpt + which check failed + drop reasons) · 2 server unreachable/timeout (maps `LLMUnavailable` reasons `llm_unavailable`/`timeout`) · 3 environment error (missing index file, no runbook chunk, bad settings). The 1-vs-2 split is the point: an outage and a degeneracy demand different operator responses, and a single exit code would re-create the ambiguity that let tonight's failure hide.

**Why a script, not startup preflight:** preflight must stay a fast existence check on the boot path; a behavioral probe costs a full LLM round-trip and belongs in the release/pre-demo checklist and CI-style runs. **Why no flags/mocks:** an opt-in probe is a probe that doesn't get run; the script reads exactly what production reads.

**Spec placement rationale:** the probe requirement lands in `rca-pipeline` (not `local-runtime`) because it *is* the LLM wrapper contract observed from outside — its assertions are the wrapper's scenarios made executable. `local-runtime` stays about launcher/migration behavior.

### D4 — Sequence and commit shape

Three commits, each independently revertable: (1) client + validators + tests, (2) probe script, (3) docs. The client commit carries the spec-behavior change and is the rollback unit; the probe and docs commits have no runtime dependencies. Docs update touches all five `json_schema strict` references in `docs/dev/architecture.md` (lines 120, 206, 378, 751, 1093) — leaving any stale reference recreates the assumption this change withdraws. The D7 risk cell is rewritten to record the *lesson* (assumption verified at a prompt size that didn't trigger the failure), not just the fix.

### D5 — Deliver the target schema in band, inside the wrapper

`complete_structured` prepends one system message carrying the instruction plus `schema.model_json_schema()` (serialized) to the caller's messages before the first attempt; the repair loop appends to that conversation, so the schema rides through retries at position zero.

**Why the wrapper, not `nodes.py`:** the wrapper is the single mediation point for the protocol — the schema *is* protocol information. Putting it in the node's prompt would leave the wrapper schema-agnostic (every future caller re-learns the lesson), and would make "the wrapper is the only code that touches the LLM HTTP response" a half-truth about the request side too. With injection in the wrapper, the graph nodes, the CLI, and the probe (Fix 3) all get correct shape delivery for free, and the existing `_SYSTEM_PROMPT` line "matches the provided schema exactly" becomes literally true without touching `nodes.py` (untouched by decree).

**Why not rely on the repair retry alone:** the apply-phase evidence shows it makes 100% of calls repair-dependent — every first attempt structurally fails, latency doubles, and the second turn is exactly where the e2e runs observed degenerate schema-valid output. Repair retry stays as the recovery path for genuine malformations; it stops being the normal path.

**Alternatives considered:**
- *Schema in `nodes.py::_build_messages`* — rejected: see above (caller-side duplication, wrapper left schema-blind).
- *Few-shot example instead of schema* — rejected: an example pins one instance, the schema pins the contract (types, required fields, enum for `dry_run_action`); the model demonstrably reads schemas (it reconstructed the shape from pydantic error text on the repair turn).
- *Keep `response_format` for shape and tolerate the degeneracy* — rejected by the variant matrix: the constrained path IS the failure on real-size prompts.

## Risks / Trade-offs

- [Raw completions are less structurally guaranteed than constrained decoding] → Pydantic strict-schema validation is unchanged as the structural gate; placeholder guards + repair retry cover the observed degeneracy; fail-closed fallback on exhaustion means the worst case is today's honest MANUAL_REVIEW, never a bogus RCA or a 5xx.
- [A different serving engine might have honored `response_format` fine] → Accepted trade-off: the boundary must work against the *actual* deployment (omlx), and raw-completion parsing is the union of both worlds — every engine that produces JSON parses identically. Re-adding the constraint, if ever, is one block + one certify run (the architecture doc's D12 model-id discipline already covers engine swaps).
- [Extraction could pick a wrong JSON object when the model emits reasoning-then-answer] → First *complete, valid* object wins; a partial/leading object fails `raw_decode` and the scan advances. Multiple-block behavior is pinned by a test.
- [Probe depends on a populated RAG index] → Exit 3 names it explicitly; the probe runs post-launch (index exists), and the checklist placement in USER_GUIDE makes the ordering unambiguous.
- [Guards reject a legitimate `"..."`-like RCA] → The literal `"..."` after strip is the only ellipsis form rejected; any real sentence containing dots passes. Scope is pinned by tests.
- [Schema-in-band raises prompt size (~1–2KB per call)] → Accepted: the schema is small relative to the incident payload, and it eliminates a full wasted generation per call (the repair turn cost ~9s). Net latency goes DOWN versus the repair-dependent path.
- [A serving engine might reject multiple system messages] → The reference engine (omlx) accepts them (verified in the apply-phase repro); a rejection would surface as `LLMUnavailable("llm_unavailable")` — fail-closed, never a 5xx — and the single-message variant is a one-line change.

## Migration Plan

**Forward:** implement per tasks.md → full suite (`uv run python scripts/run_all_tests.py`) → probe (`uv run python scripts/check_llm.py`, expect exit 0 against live omlx; exit 2 with the server down proves the distinction) → live Scenario B proof (`scripts/demo_reset.sh` → launch → pool-exhaustion flood → dashboard must show `reset_pool` → APPROVAL_REQUIRED → approve → EXECUTED with ROI from the runbook's declared `manual_triage_base_minutes: 45`) → three commits (approval-gated) → archive the change.

**Rollback:** `git revert` of the client commit restores `response_format` behavior wholesale (nothing downstream depends on extraction). The validators commit is purely additive; the probe/docs commits are independent files. No DB schema, `rag_*`, policy, or wire-contract changes — no data rollback path needed. The variant-matrix repro (`tmp/repro_llm2.py`) remains as post-rollback evidence tooling.

## Open Questions

- Should the placeholder guard later extend to `LLMCitation.quote`? Deferred by design (D2) — `validate_citations` already catches placeholder quotes downstream; revisit only if a failure mode appears where quote placeholders mask an otherwise-valid RCA.
- Does the probe need a `--json` machine-readable output for CI embedding? Deferred until a CI runner exists; the printed-diagnostics contract is sufficient for the release/pre-demo gate.
