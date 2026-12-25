# Tasks — sentinel-ops-v11

Commit order per design D6: zero-behavior-change first, the behavior change
last. The user owns the commit pass; the implementer prepares the tree and
reports gate results. Test invocation: `.venv/bin/python -m pytest <path> -q`
from the repo root.

## 1. M-3 — delete the dead DB helpers (commit 1)

- [x] 1.1 Delete `start_db()` and `close_db()` from
  `services/person-api/app/database.py:45-50` (design D1 — `engine.startup()`
  does not exist on SQLAlchemy 2.0.51; `close_db()` has zero importers).
  Re-verify zero importers with grep first. Verify:
  `.venv/bin/python -m pytest services/person-api/tests -q` green.

## 2. m-2 — `concurrency_in_use()` accessor (commit 2)

- [x] 2.1 Add `concurrency_in_use()` to `services/person-api/app/middleware.py`
  beside `reset_semaphore()` (design D4 — owns the computation and the
  `_semaphore._value` read; reads the module global at call time so the
  conftest's by-name patching still works). Verify: person-api suite green,
  with `test_endpoint_telemetry.py` / `test_telemetry_pool.py` pins holding
  unchanged (keys, `concurrency_max == 10`, `concurrency_in_use == 5`
  mid-storm, `== 0` after the storm).
- [x] 2.2 Delegate in `services/person-api/app/telemetry.py`: delete the
  `middleware_module._semaphore` reach at :14, replace the :20 formula with
  `middleware_module.concurrency_in_use()`; keep the `settings` import (still
  used at :19/:21). Verify: same pins as 2.1, wire shape byte-identical.

## 3. m-3 — minor trims (commit 3)

- [x] 3.1 Delete the duplicate M2 comment block at
  `services/person-api/app/workers.py:138-143` (keep the first copy at
  :132-137) and the dead `WorkerBase` class at
  `services/person-api/app/schemas.py:6-9` (zero importers — re-verify with
  grep; design D5). Do NOT touch any `IntegrityError`/409 handler or
  schema constraint (excluded item). Verify: person-api suite green.

## 4. M-1 — explicit client timeout + classification (commit 4)

- [x] 4.1 `services/aiops-sentinel/aiops_sentinel/config.py`: add
  `HTTP_CLIENT_TIMEOUT_SECONDS: float = 15.0` with the `@model_validator(mode="after")`
  refusing boot unless strictly `> TOOL_TIMEOUT_SECONDS` (design D2 — message
  names both knobs and values), and add `model_validator` to the pydantic
  import at :15. Verify: new T1 tests (design, Testing Philosophy) in
  `tests/test_config.py` green — equal and below refuse boot via both init
  kwargs and the env path; defaults and the 0.7/0.5 test shape pass.
- [x] 4.2 `services/aiops-sentinel/aiops_sentinel/api.py:103`: construct
  `httpx.AsyncClient(timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS)` with the
  D2 comment (lifespan `aclose()` at :183 unchanged). Verify: sentinel suite
  green — no conftest change needed (default 15.0 > fixture budget 0.5).
- [x] 4.3 `services/aiops-sentinel/aiops_sentinel/tools/handlers.py`: insert
  the `except httpx.TimeoutException` branch between the
  `(ConnectError, ConnectTimeout)` branch (:680-682) and the generic
  `TransportError` branch (:683) — design D3, message names no settings
  value. Verify: sentinel suite green, including the existing pin at
  `test_tools_execute.py:448` (`"TOOL_TIMEOUT_SECONDS" in error` — the new
  branch must not shadow the `asyncio.TimeoutError` path).
- [x] 4.4 Add the two new tests to `tests/test_tools_execute.py` beside the
  :427 timeout pin (design T2 relationship/wiring proof, T3 defensive
  branch); add the `Settings` import and extend the registry import to
  `ToolDeps, ToolError`. Verify: both new tests green; full sentinel suite
  green.

## 5. Documentation

- [x] 5.1 Append the dated v11 postscript to
  `openspec/changes/archive/2026-12-20-sentinel-ops-v10/triage.md` (design, Documentation Plan):
  SEM-PRIV superseded by the m-2 accessor; WORKERBASE trigger fulfilled by
  D5; deferred implicit-5s client sites (`cli.py:188/:343/:394`,
  `graph/workflow.py:139`, `rag/index.py:371`) with the recorded trigger.
  Verify: postscript matches the file's existing postscript format.
- [x] 5.2 Add the `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` row to the knob
  table in `services/aiops-sentinel/README.md` after the
  `SENTINEL_TOOL_TIMEOUT_SECONDS` row (:279), matching the table shape.
  Verify: row renders in the table; default and boot rule stated.

## 6. Final gate (before the user's commit pass)

- [x] 6.1 `.venv/bin/python scripts/run_all_tests.py` — all suites green.
- [x] 6.2 `.venv/bin/python scripts/certify.py` (all defaults) — OVERALL
  PASS, exit 0, compared against the Run 7 baseline
  (`reports/certification-20261220T212952Z.md`: PASS, exit 0, ~219s);
  runtime within the same order of magnitude, any section regression is a
  stop. Report both gate results to the user; do not commit.