# Design

## Context

Part of the v2+v3 remediation series; carries M7 and M8 — verification honesty. v3's thesis is truthfulness; M7 and M8 are its reflection in the verification layer: a runner whose timeouts cannot fire (and whose timeouts poison the next suite), and a harness whose "telemetry" field is a hardcoded literal that its own tests assert against themselves. The fixes are small and local — `scripts/run_all_tests.py`, `chaos/`, and a two-line corpus sync — but they decide whether a green battery means anything.

Verified mechanisms: the runner's blocking read (`for line in proc.stdout` at :156) precedes the only `wait(timeout=...)` (:161), so the budget applies after EOF — unreachable for a hung child holding stdout open; the `TimeoutExpired` handler returns a verdict without killing. The chaos harness's twelve signal literals are keyed off status codes, never the exporter; the tautology at `test_chaos_harness.py:149-150` cannot fail; the test fixtures already receive a real `InMemorySpanExporter`, so telemetry-backed assertions need no new machinery. The corpus coupling: `rag/index.py` walks `scenario_*` function bodies and collects string constants matching `_SIGNAL_RE` — **value-based, key-agnostic** — so declared literals stay extractable regardless of the dict key's name.

## Goals / Non-Goals

Goals:
- Every registered suite's timeout budget is enforceable; a hung suite is killed root-and-branch and reported TIMEOUT.
- A timed-out suite leaves no child process holding ports 8001-8003.
- The chaos harness's signal field is an honest declaration, and every scenario's claim is backed by real exported spans.
- No assertion in the harness tests cannot fail.
- The RAG corpus's chaos_signature chunks stay extractable and in sync with the renamed contract.

Non-Goals:
- No change to suite registration, budgets, or skip semantics (900s integration budget, pass-or-skip CI behavior unchanged).
- No new signal taxonomy — the declared tokens stay as they are (the corpus asserts their values).
- No exporter plumbing into the harness itself (the test layer already owns the exporter — see D3).
- No changes to production services.

## Decisions

### D1 — Deadline-bound read + process-group kill (M7)

Spawn each suite child with `start_new_session=True` (its own process group). Read stdout in a worker thread that prints lines as they arrive; the main flow joins the reader against the suite budget, so the timeout applies to the **whole child run**, not the post-EOF wait. On expiry: `os.killpg(os.getpgid(proc.pid), SIGKILL)`, then join the reader thread under a bounded grace (~2 s — the dead child's EOF unblocks it, and the grace bounds pipe teardown so the runner itself never hangs), then reap — the group covers the pytest parent *and* anything it spawned (harness subprocesses, xdist workers). `proc.kill()` alone is rejected: it leaves the group's children alive, and an orphaned pytest holding :8001-8003 fails the next suite's `port_in_use` guard — the exact cascade M7 describes. POSIX-only `killpg` is fine: the repo's targets are macOS/Linux dev and CI. The verdict shape (name/status/returncode/elapsed/summary) is unchanged; TIMEOUT now means *killed*, not *reported*.

**Alternative considered:** `selectors`-based deadline reading in the main loop. Rejected for simplicity — the worker-thread pattern keeps line printing trivial (the current loop's behavior is preserved) and the deadline logic lives in one `join(timeout)` instead of a select loop with partial-line buffering.

### D2 — `expected_signals`: the field says what it is (M8)

Rename the harness result key `otel_signals` → `expected_signals`; the docstring states the contract: declared expected signals keyed to the scenario's observable outcome, validated by the test suite against the real span exporter — **not** harness-detected telemetry. The twelve literals stay exactly where they are (inside the scenario bodies, value-extractable for the corpus); only the key and the prose change. The harness never claims detection again, and the type-level name stops lying.

**Alternative considered:** wire the exporter into the harness so the field carries real span data. Rejected as disproportionate: the test layer already owns `InMemorySpanExporter` fixtures, and a signal taxonomy mapping span attributes to tokens would be new machinery for the same truth. The declaration + verification split (D3) gets the honesty without the plumbing.

### D3 — Tests verify claims against exported spans; tautologies die (M8)

Each scenario test that runs against the instrumented app asserts two things: (1) the exported spans corroborate the scenario's claimed outcome — status codes and duration evidence from the real exporter (the fixtures already receive it); (2) the declared `expected_signals` match that telemetry reality for the observed outcome. The `len(...) > 0` literal-checks are replaced by exporter-backed assertions. The tautology at :149-150 (`assert result["success"] in (True, False)`) is deleted — its replacement asserts the failable fact: with a DB mutation the staleness path reports `success is True` and a stale message; without one, the negative path's fresh-data claim holds. A test that cannot fail is a test that lies about coverage.

### D4 — Corpus sync is two lines plus a guard (M8)

`rag/index.py`'s extraction is value-based and key-agnostic — it keeps working untouched. What changes: the chunk body line "Observed signals:" → "Declared signals:" (the corpus stops claiming observation too), and the chunk meta key `otel_signals` → `expected_signals` (`index.py:267`), with `test_rag.py`'s fixture harness text and the :399 assertion updated to match. A guard test rebuilds the corpus from the renamed real harness shape and asserts the chaos_signature chunks still carry the declared signals — corpus and harness contract cannot drift silently.

```mermaid
flowchart LR
  subgraph runner["run_all_tests.py (M7)"]
    SPAWN["spawn suite child<br/>start_new_session=True"] --> READ["worker thread reads stdout<br/>under deadline"]
    READ -->|"budget exceeded"| KILL["killpg(SIGKILL) + reap<br/>→ TIMEOUT, ports released"]
    READ -->|"child exits"| RESULT["PASS / FAIL / SKIP<br/>(verdict shape unchanged)"]
  end
  subgraph chaos["chaos/ (M8)"]
    H["harness scenario<br/>expected_signals (declared)"] --> T["test asserts exporter spans<br/>corroborate the outcome"]
    T -->|"claim false"| FAIL2["suite fails — can fail now"]
  end
  H -->|"literals in bodies<br/>(value-extractable)"| RAG["rag/index.py chaos_signature<br/>meta: expected_signals"]
```

## Risks / Trade-offs

- **killpg breadth** — the group kill reaches everything in the child's session; for suite children (pytest trees) that is exactly the intent, and `start_new_session=True` guarantees the group is the child's own, never the runner's.
- **Worker-thread reading keeps the runner alive until the child's pipes close** — the deadline join plus killpg closes them; a child that ignores SIGKILL cannot exist on the target platforms.
- **Renaming the meta key touches the corpus contract** — the values (what retrieval matches on) are unchanged; only the key name moves, and the guard test (D4) catches drift. Any external consumer of chunk meta would need the one-line rename — there are none in-repo beyond `test_rag.py:399` (grep-verified).
- **M7's fix is untestable without a deliberately hung suite** — the runner change ships with a unit-level test that spawns a child which hangs with stdout open (e.g. a sleep loop) under a short budget, asserting TIMEOUT within budget and no surviving child.

## Migration Plan

No schema, no service changes. The runner fix takes effect on the next battery run; the chaos rename lands with its test updates in the same commit series. Existing green results remain valid (no semantic change to passing suites).

## Open Questions

None — the tautology's replacement (D3) follows the two existing staleness paths the test file already exercises.

## Testing strategy

- **Runner (M7):** unit test — spawn a child that prints a line then hangs with stdout open under a 2s budget → verdict TIMEOUT within ~budget, process group dead, no child holding a test port; normal suites' verdicts and summary-line parsing unchanged.
- **Harness (M8):** every scenario test carries an exporter-backed corroboration assertion; a deliberately falsified outcome (scenario claims a 503 the app did not produce) fails the suite — the de-tautologized guarantee; no `in (True, False)`-class assertion remains (grep).
- **Corpus (M8 sync):** `test_rag.py` green against the renamed fixture; the guard test rebuilds from the renamed harness shape and asserts declared signals in the chunks.
- Full battery: `uv run pytest test_chaos_harness.py -v` from chaos/, `uv run pytest` from services/aiops-sentinel, then `uv run python scripts/run_all_tests.py` exit 0.