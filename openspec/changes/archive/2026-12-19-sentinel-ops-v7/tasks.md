# Tasks

## 1. Enforceable runner timeouts (M7)

- [x] 1.1 Rewrite `_run_suite` in `scripts/run_all_tests.py`: spawn the suite child with `start_new_session=True`; read stdout in a worker thread (line printing preserved) and bound the whole child run by the suite budget via a deadline join — never a blocking read-til-EOF that defers the timeout past the child's lifetime; on expiry `os.killpg(os.getpgid(proc.pid), SIGKILL)` the whole process group, join the stdout reader under a bounded grace (~2 s — the dead child's EOF unblocks it; the grace bounds pipe teardown so the runner itself never hangs), then reap, and report TIMEOUT with the existing verdict shape; verify: a unit-level test spawns a child that prints a line then hangs with stdout open under a short budget → TIMEOUT verdict within budget, process group dead, no child process survives holding a port; normal suites' PASS/FAIL/SKIP verdicts and summary parsing unchanged (uv run python scripts/run_all_tests.py + the runner's own test)

## 2. Harness honesty (M8)

- [x] 2.1 Rename the harness result key `otel_signals` → `expected_signals` across `chaos/harness.py` (docstring rewritten: declared expected signals keyed to the scenario's observable outcome, validated by the test suite against the real span exporter — never a claim of harness-detected telemetry); the declared literals stay inside the scenario bodies (corpus extraction is value-based); update the five assertion sites in `chaos/test_chaos_harness.py` (:44, :76, :160, :241, :310) to the new key; verify: `uv run pytest test_chaos_harness.py -v` from chaos/ green with no `otel_signals` reference remaining (grep)
- [x] 2.2 Back every scenario claim with telemetry: each scenario test asserts the real `InMemorySpanExporter`'s spans corroborate the claimed outcome (status codes / duration evidence for the observed path) and that the declared `expected_signals` match that reality; delete the tautology at :149-150 (`assert result["success"] in (True, False)`) — replace with the failable facts (with DB mutation: staleness path reports success with a stale message; without: the negative path's fresh-data claim holds); verify: a deliberately falsified outcome (scenario claiming a 503 the app did not produce) fails the suite, and no `in (True, False)`-class assertion remains (grep) (uv run pytest test_chaos_harness.py -v from chaos/)

## 3. Corpus sync (M8 coupling)

- [x] 3.1 Update `services/aiops-sentinel/aiops_sentinel/rag/index.py`: chunk body line "Observed signals:" → "Declared signals:" and chunk meta key `otel_signals` → `expected_signals` (:267 region); update `tests/test_rag.py`'s fixture harness text and the :399 assertion to the renamed key; add a guard test rebuilding the corpus from the renamed harness shape asserting the chaos_signature chunks still carry the declared signals; verify: `uv run pytest tests/test_rag.py` from services/aiops-sentinel green (uv run pytest from services/aiops-sentinel)

## 4. Integration

- [x] 4.1 Full battery green: `uv run pytest test_chaos_harness.py -v` from chaos/, `uv run pytest` from services/aiops-sentinel, then `uv run python scripts/run_all_tests.py` (exit 0) — the chaos suite now runs honest assertions and the runner's timeouts are enforceable; walkthrough recorded in this change's log.md

## Workflow follow-up

- Commits are user-owned: the operator commits this change after implementation and the full battery are green (the agent never runs `git commit`/`git push`). Archive `sentinel-ops-v7` only on explicit operator instruction. v7 is independent of v4/v5/v6/v8 in code (runner + chaos + corpus sync); its spec delta targets `live-integration-tests`, whose main-spec requirement names are stable — no stacking on unarchived deltas.