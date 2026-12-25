# Proposal

Part of the v2+v3 code-review remediation series (C1 + M1–M9). This change carries **verification honesty**: M7 (the test runner's timeouts are unreachable and timed-out children are never killed) and M8 (the chaos harness fabricates `otel_signals` and its tests assert string literals against themselves). Commits are user-owned: the operator commits after implementation and testing; the agent never runs `git commit`/`git push`.

## Why

**M7 — the runner's per-suite timeouts cannot fire, and timeouts leave orphans.** `scripts/run_all_tests.py:147-193` reads the child's stdout with a blocking `for line in proc.stdout` loop (:156) that only ends at EOF, and only then reaches `proc.wait(timeout=timeout)` (:161). A hung pytest that keeps stdout open — the normal hang signature — blocks the read forever; the 120/600/900s budgets never apply. And the `TimeoutExpired` handler (:184-193) reports but **never kills**: even the narrow-case timeout leaves an orphaned pytest holding ports 8001-8003, which then breaks the next suite through the integration harness's `port_in_use` guard (`conftest.py:361-362`). A verification tool that cannot time out, and whose timeouts poison the next run, undermines every green result it produces.

**M8 — the chaos harness fabricates telemetry and the tests assert it against itself.** `chaos/harness.py`'s docstring (line 7) claims `otel_signals` carries "OTel span descriptions or error signals detected", but every value is a hardcoded literal keyed off HTTP status (:33, :74, :107, :165, :197, :233), never read from the exporter. Tests asserting `len(result["otel_signals"]) > 0` (:44, :76, :241) verify harness code against itself. Worst offender, `test_chaos_harness.py:149-150`:

```python
if result["status_codes"] == [200]:
    assert result["success"] in (True, False), "Should handle both stale and fresh cases"
```

Every bool is in `(True, False)`, inside a conditional — this test **cannot fail**. Partial mitigation: several tests also check the real `InMemorySpanExporter` (:47-48, :79-81, :206-208, :244-246), so coverage isn't zero — but the field itself is decorative, and this is a truthfulness debt in a change whose thesis is truthfulness. The corpus coupling must survive the fix: `rag/index.py` AST-parses the harness's `scenario_*` functions into `chaos_signature` chunks (`meta={"scenario", "otel_signals"}`, body line "Observed signals:"), and `test_rag.py:399` asserts the extracted signals — extraction matches signal *values*, not field names, so the declared literals must stay extractable from the scenario bodies.

## What Changes

- **The runner's timeout becomes enforceable.** The child is spawned in its own session (`start_new_session=True`); stdout is read under a deadline (worker thread), so the budget applies to the whole child run, not the post-EOF wait. On expiry the runner kills the child's **process group** (`os.killpg`) and reaps it — no orphaned pytest survives holding ports 8001-8003, and the next suite's port guard sees clean ports.
- **The harness field tells the truth.** `otel_signals` becomes `expected_signals` — a declaration keyed to the scenario's observable outcome; the docstring states it is an expected-signals contract validated by the test suite, never a claim of harness-detected telemetry.
- **Tests verify against telemetry, not literals.** Each scenario test asserts the real `InMemorySpanExporter`'s spans corroborate the scenario's claimed outcome (status codes, durations) and that the declared expectations match that reality. The tautology at :149-150 is deleted — replaced by assertions that can fail.
- **Corpus stays in sync.** `rag/index.py` keeps AST-extracting the declared literals from the scenario bodies (extraction is value-based); the chunk body line becomes "Declared signals:" and the chunk meta key becomes `expected_signals`, with `test_rag.py`'s fixture and assertion updated — the corpus and the harness contract cannot diverge.

## Capabilities

### Modified Capabilities

- `live-integration-tests`:
  - **Master runner registration** (MODIFIED) — enforceable, process-group-killing per-suite timeouts

### New Requirements

- `live-integration-tests`: **Chaos harness signal honesty** — declared-not-detected signals, telemetry-backed assertions, no tautologies, corpus in sync

## Impact

- Code: `scripts/run_all_tests.py` (M7); `chaos/harness.py`, `chaos/test_chaos_harness.py` (M8); `services/aiops-sentinel/aiops_sentinel/rag/index.py`, `services/aiops-sentinel/tests/test_rag.py` (corpus sync only).
- No service behavior changes — the production stack is untouched; this change makes the *verification layer* honest.
- Behavior change: a hung suite now produces a TIMEOUT verdict within its budget instead of blocking the battery forever; a suite whose telemetry contradicts its declared outcome now fails the chaos suite.