# Design — sentinel-ops-v11

Post-code-review fixes: M-3 (dead DB helpers), M-1 (explicit client timeout +
`TimeoutException` classification), m-2 (concurrency accessor), m-3 minor
bits (duplicate comment + dead `WorkerBase`). Planning artifact; the user
owns the commit pass.

## Context

- System class unchanged from v10: single-node local dev stack (person-api,
  aiops-sentinel, openwindow). No external audience; failure means an
  annoyed developer, not lost revenue. Every decision below is calibrated
  to that class.
- Working tree: uncommitted v10 + v11-target diff on `main` @ `8022fa7`;
  the user owns the commit pass — D6 orders the commits.
- Four review findings are in scope; the rest stay findings-only, recorded
  with triggers (Risks/Trade-offs §Deferred, plus the v10 triage postscript
  in the Documentation Plan).

## References

| Anchor | Verified fact |
| --- | --- |
| `services/person-api/app/database.py:45-50` | `start_db()` calls `engine.startup()` — nonexistent on SQLAlchemy 2.0.51 `AsyncEngine`; `close_db()` (`engine.dispose()`) uncalled; **zero importers** (grep-verified at design time) |
| `services/person-api/app/middleware.py:12,68-71` | `_semaphore` module global; `reset_semaphore()` for test isolation |
| `services/person-api/app/telemetry.py:14,20` | cross-module private reach `middleware_module._semaphore._value`; in-use formula `max(0, settings.MAX_CONCURRENT - semaphore._value)` |
| `services/aiops-sentinel/aiops_sentinel/config.py:15,62-74,80` | pydantic import line; D4 halving-floor validator precedent (refuse boot, never clamp); `TOOL_TIMEOUT_SECONDS: float = 10.0` |
| `services/aiops-sentinel/aiops_sentinel/api.py:103,183` | `httpx.AsyncClient()` — implicit 5s; lifespan already `aclose()`s the client |
| `services/aiops-sentinel/aiops_sentinel/tools/handlers.py:669-685` | the only timeout-wrapped call; except chain `asyncio.TimeoutError` → `(ConnectError, ConnectTimeout)` → `TransportError` |
| httpx 0.28.1 | `Timeout(15.0)` sets all four phases (connect/read/write/pool); `ConnectTimeout ⊂ TimeoutException ⊂ TransportError`; **`MockTransport` does not enforce client timers** (empirical: 2s sleep returned 200 under `timeout=0.3`) |
| `services/aiops-sentinel/tests/test_tools_execute.py:427-454,500-513` | existing timeout pin (:448 names `TOOL_TIMEOUT_SECONDS`); house idiom — responder raises (`httpx.ConnectError` at :507) |
| `services/aiops-sentinel/tests/conftest.py:58-69,133-141,244-245` | `settings` fixture (`TOOL_TIMEOUT_SECONDS=0.5`; new knob stays default 15.0 → validator passes, **no conftest change**); `http`/`deps` injection fixtures |
| `services/person-api/app/schemas.py:6-9`, `app/workers.py:132-143` | dead `WorkerBase` (zero importers); duplicated M2 comment block (:132-137 kept, :138-143 dropped) |
| `scripts/certify.py`, `scripts/run_all_tests.py` | end-gate runners (all argparse defaults); Run 7 baseline `reports/certification-20261220T212952Z.md` (PASS, exit 0, 219s) |

## Goals

- Delete the dead DB helpers (M-3) — zero behavior change.
- Give the Sentinel httpx client an explicit, boot-validated timeout, and
  classify client-side timeouts as UNKNOWN/reconcile instead of "transport
  fault" (M-1).
- Move person-api's cross-module private semaphore reach behind a public
  accessor (m-2) — wire shape unchanged.
- Trim the duplicate comment and the dead `WorkerBase` (m-3 minor bits).
- Keep every existing pin green; final gate = full suites + certify vs the
  Run 7 baseline.

## Non-Goals

- No `IntegrityError`/409 handler or schema-constraint change (the m-3
  excluded item — a DB-behavior decision, deferred).
- No CI/linter/type gates (M-4), SECRET_KEY rotation (M-2), migration-0003
  repair (m-1), `/test/delay` bounding (m-4), or person-api CWD-config fix
  (m-5) — recorded as deferred items with triggers.
- No retrofit of the other implicit-5s client sites (`cli.py`,
  `graph/workflow.py`, `rag/index.py`) — recorded in the triage postscript
  with a trigger.
- No `docs/dev/architecture.md` change — the knob is a config surface, not a
  §4 frozen contract; D12/D14 are untouched by this change.

## Decisions

### D1 — M-3: delete both `start_db()` and `close_db()` (user decision)

Delete `services/person-api/app/database.py:45-50` outright; no lifespan
wiring replaces them.

Why deletion, not wiring:

- `start_db()` calls `engine.startup()` — **no such method exists** on
  SQLAlchemy 2.0.51's `AsyncEngine` (verified). First call would raise
  `AttributeError`. This is not dead-but-harmless; it is a landmine.
- `close_db()` has zero importers (grep-verified): no lifespan, no tests,
  no scripts call it.
- Deleting both is zero-behavior-change: nothing executes differently.

Rejected alternative: wire `close_db()` into a FastAPI lifespan as shutdown
hygiene. That adds a shutdown path nobody exercises today; on this
single-node stack, uvicorn's graceful shutdown plus process exit already
reclaim the pool.

**Revisit trigger:** pgbouncer introduction, or abnormal-termination log
noise (unclean pool teardown) → reintroduce `close_db()` behind a lifespan
shutdown hook. `startup()` stays never-added — SQLAlchemy 2.x has no
equivalent, and pool pre-warming would be its own concern with its own
design.

### D2 — M-1 knob: `HTTP_CLIENT_TIMEOUT_SECONDS` + boot validator (user decision)

New field in `services/aiops-sentinel/aiops_sentinel/config.py`, placed
after `TOOL_TIMEOUT_SECONDS` (:80):

```python
    # v11 M-1 — the httpx client's timeout, explicit (httpx's implicit
    # default is 5s — invisible in this file, enforced somewhere else).
    # Relationship invariant: MUST be strictly > TOOL_TIMEOUT_SECONDS.
    # wait_for(TOOL_TIMEOUT) wraps the client call; if the client timer
    # fires first — or at the same instant — the timeout is misattributed
    # to a transport fault instead of the D14 side-effect budget, and the
    # reconcile wording names the wrong knob. Equality is a race: two
    # timers, one deadline. The validator REFUSES BOOT (raise at config
    # load, message names both values), never clamps — same posture as
    # the D4 halving floor (:62-74).
    HTTP_CLIENT_TIMEOUT_SECONDS: float = 15.0

    @model_validator(mode="after")
    def _client_timeout_above_tool_budget(self) -> "Settings":
        if self.HTTP_CLIENT_TIMEOUT_SECONDS <= self.TOOL_TIMEOUT_SECONDS:
            raise ValueError(
                f"HTTP_CLIENT_TIMEOUT_SECONDS ({self.HTTP_CLIENT_TIMEOUT_SECONDS!r}) "
                f"must be strictly > TOOL_TIMEOUT_SECONDS "
                f"({self.TOOL_TIMEOUT_SECONDS!r}) — the D14 side-effect "
                "budget must fire before the client timer, or timeouts are "
                "misattributed to a transport fault instead of the budget"
            )
        return self
```

Import line change, config.py:15:

```python
from pydantic import Field, field_validator, model_validator
```

Defaults and test posture:

- Default 15.0 > default budget 10.0 and > test budget 0.5 → every existing
  construction path (prod default, conftest `settings` fixture, certify)
  passes the validator with **no conftest change**.
- Refuse-boot, never clamp — the D4 precedent (`test_config.py:1-14`: "a
  silently clamped knob hides misconfiguration, a boot failure names it").

Client construction, `api.py:103`:

```python
    # v11 M-1 — explicit timeout; the boot validator (config.py) guarantees
    # it sits strictly above TOOL_TIMEOUT_SECONDS, so wait_for's deadline
    # is always the effective one.
    http = httpx.AsyncClient(timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS)
```

The lifespan already `aclose()`s this client (api.py:183) — no teardown
change.
### D3 — M-1 handler: a `TimeoutException` branch between connect-failure and generic transport

Insert one branch in `handlers.py`, between the `(ConnectError, ConnectTimeout)`
branch (:680-682) and the generic `TransportError` branch (:683):

```python
    except httpx.TimeoutException as exc:
        # v11 M-1 — Read/Write/Pool timeout: the request MAY have landed
        # (a read stall means the POST went out). UNKNOWN, reconcile —
        # never the pre-write "never reached" verdict. ConnectTimeout is
        # already caught above (it means the connection never formed).
        # The message names NO settings value: this branch also guards
        # injected clients whose timeout is not ours to name.
        outcome = "UNKNOWN"
        error = (
            f"client-side timeout mid-call ({exc!r}) — outcome unproven; "
            "reconcile required (D14)"
        )
```

Why this chain position is the whole decision:

```mermaid
flowchart TD
    A["await asyncio.wait_for(deps.http.post(...), timeout=TOOL_TIMEOUT_SECONDS)"] --> B{which exception surfaces}
    B -->|"asyncio.TimeoutError — the D14 budget fired"| C["UNKNOWN — names TOOL_TIMEOUT_SECONDS, reconcile (unchanged, :673-679)"]
    B -->|"ConnectError / ConnectTimeout — connection never formed"| D["FAILED — never reached person-api (unchanged, :680-682)"]
    B -->|"Read / Write / PoolTimeout — NEW v11 M-1"| E["UNKNOWN — client-side timeout, outcome unproven, reconcile"]
    B -->|"any other TransportError"| F["UNKNOWN — transport fault mid-call (unchanged, :683-685)"]
    B -->|"response"| G["status mapping unchanged (:686+)"]
```

- `ConnectTimeout ⊂ TimeoutException`: the new branch MUST sit below the
  connect branch, or it would swallow "never reached" (FAILED) into UNKNOWN.
- `TimeoutException ⊂ TransportError`: at this position the new branch
  shadows Read/Write/PoolTimeout away from the generic "transport fault"
  wording — which is the fix. ConnectTimeout stays FAILED because its
  branch catches it first.
- The message names no settings value. The prod client's timeout is
  guaranteed above the tool budget (D2), so at this branch position only
  Read/Write/Pool timeouts can arrive — and for an *injected* client
  (tests, future callers) naming a Sentinel knob would be a lie.
- PoolTimeout lands in UNKNOWN by design — conservative direction: the
  reconcile queue proves it. If reconcile ever shows PoolTimeout is always
  not-applied, the wording can tighten then (trigger recorded in Deferred).

### D4 — m-2: `concurrency_in_use()` accessor in middleware; telemetry delegates

New public function in `services/person-api/app/middleware.py`, beside
`reset_semaphore()` (:68-71):

```python
def concurrency_in_use() -> int:
    """Slots currently held by in-flight requests.

    The semaphore starts at MAX_CONCURRENT and decrements per acquire, so
    in-use is the deficit. The accessor OWNS the computation and the
    private reach (D12 — no cross-module private access): callers never
    touch ``_semaphore`` themselves. It reads the module global at CALL
    time — ``reset_semaphore`` swaps it, and the next read sees the new
    object (test isolation holds).
    """
    return max(0, settings.MAX_CONCURRENT - _semaphore._value)
```

`telemetry.py` changes — delete the private reach at :14 and delegate:

```python
# before (:14, :20)
    semaphore = middleware_module._semaphore
    ...
        "concurrency_in_use": max(0, settings.MAX_CONCURRENT - semaphore._value),

# after
        "concurrency_in_use": middleware_module.concurrency_in_use(),
```

The `settings` import in telemetry.py stays (:5) — still used by
`concurrency_max` (:19) and `wait_timeout_ms` (:21).

Contract notes:

- **Wire shape unchanged** — same JSON keys, same values. Every
  `test_telemetry_pool.py` pin holds (keys, `concurrency_max == 10`,
  `concurrency_in_use == 5` mid-storm, `== 0` after the storm).
- The person-api conftest patches `app.middleware._semaphore` **by name**
  (conftest.py:98/:107). The accessor reads the module global at call
  time, so a patched global is honored — no test change.
- Supersedes v10 triage's SEM-PRIV WON'T-FIX ("public API exposes no
  counter"): the accessor IS that counter surface, without changing the
  wire. Recorded in the triage postscript (Documentation Plan).

### D5 — m-3 minor bits: duplicate comment + dead `WorkerBase`

Two deletions, zero behavior change:

1. `services/person-api/app/workers.py:138-143` — delete the second copy of
   the M2 commit-before-invalidation comment (the first copy at :132-137
   stays; byte-identical duplicate, verified).
2. `services/person-api/app/schemas.py:6-9` — delete `class WorkerBase`.
   Zero importers (grep-verified); `WorkerCreate`/`WorkerUpdate` are
   self-contained and stay. This fulfills v10 triage's WORKERBASE trigger
   ("if a future schemas change touches this file, drop it then") — this
   change touches the file.

Explicitly OUT of m-3 (user decision): the `IntegrityError`/409 handler and
any schema-constraint change. That is a DB-behavior decision — deferred
item with trigger below.

### D6 — commit order and gates

Zero-behavior-change commits first, the behavior change last:

| # | Commit content | Gate before commit |
| --- | --- | --- |
| 1 | M-3 — delete `start_db`/`close_db` (D1) | `pytest services/person-api/tests -q` green |
| 2 | m-2 — accessor + telemetry delegation (D4) | person-api suite green; `test_telemetry_pool.py` pins hold |
| 3 | m-3 — comment + `WorkerBase` trims (D5) | person-api suite green |
| 4 | M-1 — knob + validator + client timeout + handler branch + 3 new tests (D2, D3) | sentinel suite green incl. new tests |

Final gate (after commit 4, before the user commits):

- `.venv/bin/python scripts/run_all_tests.py` — all suites green.
- `.venv/bin/python scripts/certify.py` (all defaults) — OVERALL PASS,
  exit 0, compared against the Run 7 baseline
  (`reports/certification-20261220T212952Z.md`: PASS, exit 0, 219s).
  Runtime within the same order of magnitude (~219s ± noise); any section
  regression is a stop, not a note.

The user runs the commit pass; the implementer prepares the tree and
reports gate results.

## Interfaces

New configuration surface (Sentinel `Settings`, `SENTINEL_` env prefix):

| Env var | Field | Default | Rule |
| --- | --- | --- | --- |
| `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` | `HTTP_CLIENT_TIMEOUT_SECONDS: float` | `15.0` | Boot validator: strictly `> TOOL_TIMEOUT_SECONDS`, message names both values |

Boot-failure mode: `pydantic.ValidationError` at config load — before
preflight, before any network I/O; the process exits non-zero naming both
knobs and their values. Same failure shape as the D4 halving-floor
validator.

New internal function (person-api): `app.middleware.concurrency_in_use()
-> int` — module-internal API, not HTTP surface.

No HTTP wire changes anywhere: telemetry response keys identical; handler
outcome vocabulary unchanged (UNKNOWN/FAILED/SUCCEEDED/REJECTED — only the
*error wording* on one new classification path changes, and no existing
test or dashboard parses that wording).

Unchanged: conftest fixtures, `ToolDeps` shape (registry.py:48-55),
lifespan teardown, MCP surface, all other knobs.

## Testing Philosophy

House rules (D12): no mocks of internals, protocol injection, real handlers
against real tmp SQLite. The three new tests follow the file-local idioms
exactly — `test_config.py`'s validator tests, `test_tools_execute.py`'s
FakeRemote arming and raising-responder idiom (:507).

One empirical constraint shapes the suite: **`MockTransport` does not
enforce client timers** (verified: a 2s-sleep responder returns 200 under
`timeout=0.3`). So no in-test httpx client timer ever fires; the coverage is
a three-part composition instead of one end-to-end timer firing:

1. **Ordering guarantee** — pinned at boot by the validator (T1).
2. **Effective-classification guarantee** — with a valid relationship, the
   tool budget is the deadline that fires, and the error names it (T2).
3. **Defensive-branch guarantee** — whenever a `TimeoutException` *does*
   surface (real network read stall, injected client), it classifies
   UNKNOWN/reconcile, never "transport fault" (T3).

Rejected alternative: a real socket server inside the test to make a client
timer fire for real — socket flakiness in the suite for a property httpx
already guarantees, against the FakeRemote house idiom. Not worth it.

### T1 — validator (in `tests/test_config.py`, beside the threshold tests)

Follows the file's existing idiom: direct init kwargs + the env-var path
("what refuses boot means in production").

```python
@pytest.mark.parametrize("client_t", [10.0, 5.0])
def test_client_timeout_at_or_below_tool_budget_refuses_boot(
    client_t: float,
) -> None:
    # v11 M-1: equality is a race (two timers, one deadline); below is
    # misattribution. The message names BOTH knobs and values.
    with pytest.raises(ValidationError) as exc_info:
        Settings(HTTP_CLIENT_TIMEOUT_SECONDS=client_t)  # budget default 10.0
    msg = str(exc_info.value)
    assert "HTTP_CLIENT_TIMEOUT_SECONDS" in msg
    assert "TOOL_TIMEOUT_SECONDS" in msg


def test_client_timeout_relationship_defaults_and_test_shape_pass() -> None:
    # prod default (15.0 > 10.0) and the suite's shape (0.7 > 0.5).
    assert Settings().HTTP_CLIENT_TIMEOUT_SECONDS == 15.0
    Settings(TOOL_TIMEOUT_SECONDS=0.5, HTTP_CLIENT_TIMEOUT_SECONDS=0.7)


def test_client_timeout_env_path_refuses_boot(monkeypatch) -> None:
    # The env-var path — how an operator actually misconfigures this.
    monkeypatch.setenv("SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS", "5.0")
    with pytest.raises(ValidationError):
        Settings()
```

Note: the env-path test must clear any `SENTINEL_TOOL_TIMEOUT_SECONDS`
interference only if the suite environment sets one — verified none does
(`scripts/`, `integration/`, `chaos/` grep clean), so the default 10.0
applies and 5.0 < 10.0 fails. If a future harness exports it, the test
adds a `monkeypatch.delenv` — noted, not built.

### T2 — relationship/wiring proof (in `tests/test_tools_execute.py`, beside the :427 timeout pin)

```python
async def test_execute_explicit_client_timeout_keeps_tool_budget_at_the_front(
    seed_approval, seed_operation, remote, db, retriever
):
    # v11 M-1: the api.py wiring shape — a client with an explicit timeout
    # strictly ABOVE the tool budget (0.7 > 0.5). The budget must be the
    # effective deadline: UNKNOWN names TOOL_TIMEOUT_SECONDS. (MockTransport
    # does not enforce client timers — that is the point: wait_for owns the
    # deadline; the ordering guarantee itself is pinned by the boot
    # validator, test_config.py.)
    settings = Settings(TOOL_TIMEOUT_SECONDS=0.5, HTTP_CLIENT_TIMEOUT_SECONDS=0.7)
    client = httpx.AsyncClient(
        transport=remote.transport(),
        timeout=settings.HTTP_CLIENT_TIMEOUT_SECONDS,
    )
    deps = ToolDeps(db=db, settings=settings, http=client, retriever=retriever)
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    async def slow(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2)  # >> TOOL_TIMEOUT_SECONDS=0.5
        return httpx.Response(200, json={})

    remote.route("POST", "/api/v1/remediation/flush_cache", slow)
    try:
        out = await execute_remediation(_call(approval_id=thread), deps)
    finally:
        await client.aclose()

    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    attempt = await last_attempt(db, op_id)
    assert "TOOL_TIMEOUT_SECONDS" in attempt["error"]
```

Import additions to the test file: `from aiops_sentinel.config import
Settings`, and extend the registry import to
`from aiops_sentinel.tools.registry import ToolDeps, ToolError`.

### T3 — defensive branch (in `tests/test_tools_execute.py`, after T2)

```python
async def test_execute_client_read_timeout_is_unknown_reconcile_never_transport_fault(
    seed_approval, seed_operation, remote, db, deps
):
    # v11 M-1 defense: wherever a TimeoutException surfaces from the
    # client (real read stall, injected client), it settles UNKNOWN +
    # reconcile — never the generic "transport fault" wording, never the
    # pre-write "never reached" verdict. House idiom: the responder
    # RAISES (cf. the ConnectError sim at :507) — MockTransport does not
    # enforce client timers, so a slow sleep cannot produce a ReadTimeout
    # in-test; the raise simulates the exception httpx would deliver.
    thread = await seed_approval()
    op_id = await seed_operation(thread)

    def stalled(req: httpx.Request):
        raise httpx.ReadTimeout("read timed out", request=req)

    remote.route("POST", "/api/v1/remediation/flush_cache", stalled)
    out = await execute_remediation(_call(approval_id=thread), deps)

    assert out.status == "UNKNOWN"
    assert (await get_operation(db, op_id))["status"] == "UNKNOWN"
    attempt = await last_attempt(db, op_id)
    assert "reconcile" in attempt["error"]
    assert "transport fault" not in attempt["error"]
    assert "never reached" not in attempt["error"]
```

The raise propagates through `MockTransport` and `asyncio.wait_for`
unchanged (verified: `ReadTimeout` is an `Exception`, not a cancellation —
`wait_for` lets it through; the new branch catches it).

### Pins that must stay green (no edits to these)

- `test_tools_execute.py:448` — `"TOOL_TIMEOUT_SECONDS" in error` (existing
  timeout pin; the new branch must not shadow the `asyncio.TimeoutError`
  path).
- `test_operations.py:224-232` — timeout/5xx settle semantics.
- `test_telemetry_pool.py` — keys, `concurrency_max == 10`,
  `concurrency_in_use == 5` mid-storm, `== 0` after the storm (D4 wire
  identity).
- person-api `conftest.py:96-109` — `_semaphore` patched by name; the
  accessor's call-time global read honors it.

## Documentation Plan

1. **v10 triage postscript** — append a dated postscript to
   `openspec/changes/archive/2026-12-20-sentinel-ops-v10/triage.md` (v10 was
   archived during v11 planning; the file already carries postscript
   precedent — "Implementation-time re-grounding (task 8.3)"):
   - **SEM-PRIV superseded**: v10's WON'T-FIX ("public API exposes no
     counter") is overtaken — v11 m-2's `concurrency_in_use()` accessor IS
     that counter surface, wire shape unchanged.
   - **WORKERBASE trigger fulfilled**: v10 recorded "if a future schemas
     change touches this file, drop it then"; v11 D5 drops it.
   - **Deferred implicit-5s client sites**: `cli.py:188/:343/:394`,
     `graph/workflow.py:139`, `rag/index.py:371` construct clients without
     explicit timeouts. v11 fixes only the side-effect path (the one with a
     reconcile contract). **Trigger:** a real 5s timeout observed on any of
     those paths, or the injected-client pattern becoming standard →
     retrofit the same knob pattern per site.
2. **Sentinel README knob table** — one row after `SENTINEL_TOOL_TIMEOUT_SECONDS`
   (`services/aiops-sentinel/README.md:279`), matching the table's shape:

   ```text
   | `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` | `15.0` | httpx client timeout; boot refuses unless strictly > `SENTINEL_TOOL_TIMEOUT_SECONDS` (v11 M-1) |
   ```

3. **`docs/dev/architecture.md`** — no change. The knob is a config
   surface, not a §4 frozen contract; D12/D14 semantics are untouched; the
   deferred-item triggers live in the triage postscript per the v10
   precedent.

## Risks / Trade-offs

| Risk | Assessment | Mitigation / trigger |
| --- | --- | --- |
| Boot refusal on equality surprises an operator who lowers `TOOL_TIMEOUT_SECONDS` above the client knob | Intended — that is the D4 posture: a boot failure names the misconfiguration; clamping would hide it | Message names both knobs and values; README row documents the rule |
| PoolTimeout classified UNKNOWN though the connection never formed | Conservative direction — the reconcile queue proves not-applied; a wrong UNKNOWN costs one reconcile, a wrong FAILED costs a missed side effect | Trigger: reconcile evidence shows PoolTimeout always not-applied → tighten the wording then |
| No in-test firing of a real client timer (MockTransport gap) | Coverage is the three-part composition (T1 ordering, T2 classification, T3 branch); httpx's own timer enforcement is upstream-guaranteed | Rejected alternative recorded in Testing Philosophy; if httpx ever ships an enforceable test transport, T2/T3 could consolidate |
| `_semaphore._value` is an asyncio internal | The formula already exists and passes the suite on Python 3.12; the accessor relocates it, does not invent it | Trigger: `test_telemetry_pool` fails after a Python upgrade → switch to a counting wrapper at acquire/release |
| Deletions (D1, D5) break an unseen importer | Zero importers grep-verified at design time for `start_db`, `close_db`, `WorkerBase` | Re-verify with grep at implementation time (cheap); suites are the backstop |

### Deferred (findings recorded, not built — each with its trigger)

- **M-2** hardcoded dev SECRET_KEY — `apps/openwindow/openwindow/config/django_settings.py:12`
  (`django-insecure-...-change-me`). Trigger: any deployment beyond this
  localhost box → env-sourced key with boot refusal when unset.
- **M-4** no CI / linter / type gates. Trigger: first external contributor
  or a scheduled-run requirement → add the runner + gates.
- **m-1** migration `0003` edited after creation
  (`apps/openwindow/openwindow/incidents/migrations/0003_incident_raw_log_incident_roi.py`).
  Trigger: any second environment applies migrations from scratch or the
  edited version diverges from an applied one → new migration, never amend.
- **m-4** unbounded `/test/delay` (`services/person-api/app/test_routes.py:27`).
  Trigger: person-api exposed beyond local dev → bound or strip test routes.
- **m-5** person-api config is CWD-relative (`app/config.py:6,26` —
  `load_dotenv()` + `env_file=".env"`). Trigger: person-api launched from a
  directory other than the service root → anchor to service root (Sentinel's
  v9 m15 pattern).
- **m-3 excluded item** — `IntegrityError`/409 handler + schema-constraint
  decision. Trigger: a duplicate-worker insert observed, or the constraint
  question resurfacing in review → decide DB behavior first, then handler.
- Implicit-5s client sites — see Documentation Plan item 1 (trigger: real
  5s timeout observed, or injected-client pattern standardizes).

## Open Questions

None. D1 (delete both) and D2 (validated knob, refuse boot) were decided by
the user; every anchor and library fact above is verified against the live
tree and installed versions.
