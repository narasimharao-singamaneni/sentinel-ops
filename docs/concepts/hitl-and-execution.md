# HITL and Execution

Everything after the policy gate routes to `APPROVAL_REQUIRED` lives here: the approval row's lifecycle, the claim protocol that records a human decision, the graph resume, the D14 operation transaction that executes the whitelisted action exactly once, and the reconciliation/retry/sweep machinery that keeps the ledger honest when things go wrong. The gate's decision table is [policy-gate.md](policy-gate.md); the node wiring is [rca-pipeline.md](rca-pipeline.md).

Sources, all under `services/aiops-sentinel/aiops_sentinel/`:

| File | Role |
|---|---|
| `store/approvals.py` | Approval-row CRUD + the guarded decision claim (D9) |
| `store/operations.py` | Operation/attempt CRUD, guarded transitions, crash-window sweep, retention prunes (D14) |
| `store/db.py` | The DDL for all three ledgers + the timestamp convention |
| `graph/nodes.py` | `policy_gate` writes, `execute_remediation` node, the incident-status write |
| `tools/handlers.py` | `execute_remediation` handler, `_settle_pending_operation`, reconcile handlers |
| `api.py` | `compose_execute_decision`, `acknowledge_core`, `reconcile_core`, `retry_core`, `require_control_token` |
| `approval_sweep.py` | Expired-row settlement + parked-thread recovery |

## Two ledgers, one writer each

Decisions and outcomes live in separate tables with separate writer sets. `store/approvals.py`'s module docstring states the split:

```python
"""Approval-row access — complete CRUD for the approvals lifecycle (D9/D14).

Task 4.1 landed the execute-path subset (get/insert-if-absent); Task 5.1
completed it: list queries, the guarded decision claim, the EXPIRED marking,
and the retention prune. The gate (5.3) remains the sole writer of
PENDING/AUTO_APPROVED rows; the /api/v1/execute claim is the sole writer of
APPROVED/REJECTED decisions and the acknowledge endpoint the sole writer of
ACKNOWLEDGED — this module provides the statements, the endpoints compose
them (D9's writer split).
"""
```

The DDL (`store/db.py`, verbatim) pins both vocabularies as CHECK constraints:

```sql
CREATE TABLE IF NOT EXISTS approval_requests (
    thread_id     TEXT PRIMARY KEY,            -- incident-{fp16}-{uuid8} (<255 chars)
    incident_fp   TEXT NOT NULL,               -- sha256(service|signature|endpoint)[:16]
    service       TEXT NOT NULL,
    action        TEXT NOT NULL,               -- whitelisted action name
    target        TEXT NOT NULL,
    risk_class    TEXT NOT NULL CHECK (risk_class IN ('low','high')),
    confidence    REAL NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('approval','auto')),
    status        TEXT NOT NULL CHECK (status IN
                   ('PENDING','APPROVED','REJECTED','EXPIRED','ACKNOWLEDGED','AUTO_APPROVED')),
    trace_id      TEXT,
    created_at    TEXT NOT NULL,
    expires_at    TEXT,                        -- PENDING only
    decided_at    TEXT,
    approved_by   TEXT,
    note          TEXT,
    incident_id   TEXT                         -- v3 D3: the openwindow incident id from
                                               --   the gate's pre-interrupt ingest push,
                                               --   persisted because an interrupted node's
                                               --   state update never lands — the resume
                                               --   replay re-reads it from THIS row
);
```

```sql
CREATE TABLE IF NOT EXISTS operations (
    operation_id    TEXT PRIMARY KEY,          -- op-{uuid4hex} — stable identity (D14)
    idempotency_key TEXT NOT NULL UNIQUE,      -- defaults to operation_id; dedupes
                                               --   retries/replays (D14)
    thread_id       TEXT NOT NULL UNIQUE,      -- originating thread; also the gate's
                                               --   insert-if-absent key (D4 rule 1)
    incident_fp     TEXT NOT NULL,
    service         TEXT NOT NULL,
    action          TEXT NOT NULL,             -- immutable: written once, never updated
    target          TEXT NOT NULL,             -- immutable
    risk_class      TEXT NOT NULL CHECK (risk_class IN ('low','high')),
    dry_run_json    TEXT NOT NULL,             -- immutable: frozen at decision time
    model           TEXT NOT NULL,             -- QWEN_MODEL at decision time (D1 evidence)
    approval_ref    TEXT NOT NULL,             -- approval_requests.thread_id that
                                               --   authorizes this operation
    evidence_json   TEXT,                      -- citations + trace/request ids at decision
    status          TEXT NOT NULL CHECK (status IN
                   ('PENDING','EXECUTING','SUCCEEDED','FAILED','UNKNOWN','REJECTED','EXPIRED','ACKNOWLEDGED')),
    trace_id        TEXT,                      -- last seen; attempts carry their own
    created_at      TEXT NOT NULL,
    decided_at      TEXT,                      -- approval decision time
    settled_at      TEXT,                      -- terminal-status time
    reconcile_json  TEXT,                      -- last reconciliation result (D14)
    reconciled_at   TEXT
);
```

`execution_attempts` is the third table — one row per actual handler invocation (`attempt_no` 1-based per operation, `mode` CHECK `('auto','approved')`, `status` CHECK `('STARTED','SUCCEEDED','FAILED','UNKNOWN')`, plus `duration_ms`/`result_json`/`error`/`roi_json`). The full DDL is in `store/db.py`.

| Ledger | Records | Sole writers |
|---|---|---|
| `approval_requests` | The human decision | Gate (PENDING/AUTO_APPROVED), `/api/v1/execute` claim (APPROVED/REJECTED), acknowledge (ACKNOWLEDGED), sweep/claim-miss (EXPIRED) |
| `operations` | The action's outcome | Gate creates (PENDING); execute handler transitions; reconcile/retry endpoints settle UNKNOWN |
| `execution_attempts` | Each invocation | Execute handler only (open + finish) |

## The approval lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING : gate inserts (APPROVAL_REQUIRED)
    [*] --> AUTO_APPROVED : gate synthesizes (AUTO)
    PENDING --> APPROVED : execute claim, approved=true
    PENDING --> REJECTED : execute claim, approved=false
    PENDING --> EXPIRED : TTL passes (sweep or claim-miss marking)
    PENDING --> ACKNOWLEDGED : acknowledge endpoint
    APPROVED --> [*] : resumes graph, handler executes
    REJECTED --> [*] : resumes graph, operation -> REJECTED
    AUTO_APPROVED --> [*] : executes inline, no interrupt
```

The decision claim is the only way a PENDING row becomes APPROVED or REJECTED — one conditional statement whose WHERE carries the TTL (`store/approvals.py`):

```python
async def claim_approval(
    db: aiosqlite.Connection,
    thread_id: str,
    *,
    to_status: str,
    approved_by: str | None = None,
    note: str | None = None,
    now_text: str | None = None,
) -> bool:
    """The guarded decision claim — ONE conditional statement (Interfaces,
    verbatim):

    ``UPDATE approval_requests SET status=?, decided_at=?, approved_by=?,
    note=? WHERE thread_id=? AND status='PENDING' AND expires_at > ?``

    Lands only against a live, unexpired PENDING row: the TTL is enforced by
    the claim itself, against the DB row (D4 rule 3). ``to_status`` is
    APPROVED/REJECTED (the execute endpoint — the sole writer of
    approve/reject claims) or ACKNOWLEDGED (the acknowledge endpoint — the
    narrower third-terminal writer, same statement shape). False = the claim
    missed; the caller disambiguates with one follow-up read (NOT_FOUND /
    EXPIRED / ALREADY_DECIDED) and in EVERY such branch the graph is NOT
    resumed.
    """
```

Two execution-authorizing statuses exist (`store/approvals.py`):

```python
# Statuses that authorize execution (D4 rule 4 / D8: AUTO mode synthesizes
# AUTO_APPROVED, so every decided-and-authorizable row is one of these).
EXECUTABLE_STATUSES = ("APPROVED", "AUTO_APPROVED")
```

Insert-if-absent is `ON CONFLICT(thread_id) DO NOTHING` — never `DO UPDATE`, per the module docstring: "a DO UPDATE would reset `expires_at` on resume and resurrect decided rows — the rejected probe finding, Task 5.1's -v."

## What the gate writes before it pauses

On `APPROVAL_REQUIRED`, `policy_gate` (`graph/nodes.py`) performs, in order: the D14 operation insert, the approval-row insert, the best-effort openwindow ingest push, then `interrupt()`. Every write before the interrupt is insert-if-absent or a read, which is what makes resume's re-execution-from-the-top idempotent (the node comment):

```python
    # ------------------------------------------------------------------
    # 3. policy_gate (D8 pure decision + D14 operation/approval writes +
    #    the D9 claim protocol + the v3 D3 ingest push). Pure until the
    #    interrupt: every write before it is insert-if-absent or a read,
    #    and the one side effect (the best-effort ingest push) is guarded
    #    at node entry, so resume's re-execution-from-the-top is
    #    idempotent (the gate-purity regression guard pins it).
    # ------------------------------------------------------------------
```

The replay guard runs at node entry, before any write of this execution:

```python
        # v3 D3 replay guard — checked at node entry, BEFORE any write of
        # this execution: a prior approval or operation row for the
        # thread_id means this is a Command(resume=...) replay (LangGraph
        # re-executes an interrupted node from the top), and the ingest
        # push must NOT fire again — an approval landing after the ingest
        # dedupe window but within the approval TTL would otherwise create
        # a duplicate incident. The explicit entry read (not the operation
        # insert's _inserted flag) covers all three outcomes uniformly —
        # MANUAL_REVIEW returns before that insert.
        prior_approval = await get_approval(db, state.thread_id)
        prior_operation = (
            None
            if prior_approval is not None
            else await get_operation_by_thread(db, state.thread_id)
        )
        is_replay = prior_approval is not None or prior_operation is not None
```

The interrupt payload reads `expires_at` from the row, not from a recomputed clock — so the payload is byte-identical across gate re-executions:

```python
        # APPROVAL_REQUIRED: PENDING row with a TTL. The interrupt payload
        # reads expires_at FROM THE ROW — on gate re-execution the
        # insert-if-absent leaves the row untouched, so the payload is
        # byte-identical across runs (a recomputed now+TTL would drift).
```

And the pause itself carries a response schema, so a malformed resume never lands:

```python
        # PAUSES HERE (pre-commit validation, D2): a malformed resume
        # leaves the interrupt pending and retryable — response_schema
        # validates at the resume boundary, so the value arriving here is
        # schema-valid by construction.
        resume_value = interrupt(
            payload.model_dump(mode="json"), response_schema=ApprovalDecision
        )
        decision_in = ApprovalDecision.model_validate(resume_value)
```

### The claim protocol: the gate verifies, never decides

After the interrupt resumes, the gate re-reads the row and checks that a claim landed. It never writes the decision itself (D9 — no transition has two writers):

```python
        # CLAIM PROTOCOL (D9): /api/v1/execute already recorded the
        # decision — a single conditional UPDATE (PENDING ->
        # APPROVED/REJECTED WHERE expires_at > now) — and resumes only
        # when the claim landed. The gate NEVER writes the decision; it
        # verifies the claim, so no transition has two writers (a second
        # dashboard click or a replayed POST races nothing here).
        row = await get_approval(db, state.thread_id)
        if row is None or row["status"] not in ("APPROVED", "REJECTED"):
            # Defensive: no claim landed (stale/forged Command, or the row
            # was settled between claim and resume). Nothing is decided
            # here — expire the operation (guarded transition; a miss
            # means another writer settled it first) and terminate through
            # finalize; no handler invocation ever runs.
            await transition_operation(
                db, op_id, to_status="EXPIRED", from_statuses=("PENDING",)
            )
            return {
                "policy": decision.model_dump(mode="json"),
                "approval": None,
                "incident_id": row["incident_id"] if row is not None else None,
            }
        approved = row["status"] == "APPROVED"  # the claimed ROW decides, not the resume value
```

The resume value (`ApprovalDecision`) satisfies the interrupt boundary's shape; the ROW is the authority. A defensive-path row (settled between claim and resume, or a forged resume) expires the operation and routes to finalize — no handler invocation ever runs.

## The execute endpoint: six outcomes

`POST /api/v1/execute` is v2's sole writer of approve/reject decisions (`api.py`):

```python
# ---------------------------------------------------------------------------
# POST /api/v1/execute (Task 5.5 — THE BREAKING FLIP)
# ---------------------------------------------------------------------------
#
# v2's sole writer of approval decisions (design: "the endpoint is the sole
# writer of approve/reject decisions"). The v1 body {incident_id,
# dry_run_payload} is REPLACED, not preserved — openwindow's approval queue
# (the sole decision surface) posts the v2 body server-side in the same
# commit that retires the v1 approve view ("both flip together"). Malformed
# bodies -> 422 (Pydantic); every valid request -> 200 carrying the lifecycle
# outcome (never-5xx posture, same as every other endpoint).
```

The composition helper's contract (`compose_execute_decision`):

```python
    """The six-outcome execute lifecycle (design POST /api/v1/execute) as
    a reusable helper — NO route (Task 5.5 wires the endpoint).

    Claim-first (D9): ONE conditional claim (:func:`claim_approval`)
    records the decision; the graph is resumed ONLY when the claim landed,
    and the gate then verifies the claimed ROW — it never re-decides. A
    claim miss resumes NOTHING: one follow-up read disambiguates
    NOT_FOUND / EXPIRED / ALREADY_DECIDED / IN_PROGRESS. Expiry is thus
    enforced by the claim itself, against the DB row — never against the
    checkpoint or in-memory state (D4 rule 3). The operation record
    remains the authority for outcome (D14): a re-executed SUCCEEDED
    operation answers ALREADY_DECIDED with the recorded attempt attached;
    a live EXECUTING operation answers IN_PROGRESS rather than starting a
    second handler invocation."""
```

| Outcome | When |
|---|---|
| `EXECUTED` | Claim landed; the handler ran exactly once. `operation_status` carries the truth (SUCCEEDED/FAILED/UNKNOWN) — the endpoint's enum describes what the ENDPOINT did, the outcome rides the operation record |
| `REJECTED` | Claim landed with `approved=false`; operation moved REJECTED; no execution ran |
| `EXPIRED` | Claim missed and the row is PENDING past TTL (necessarily — the claim's WHERE enforces it); row AND operation settled EXPIRED; nothing resumed |
| `ALREADY_DECIDED` | Claim missed; row already decided (or operation already SUCCEEDED — recorded attempt attached) |
| `NOT_FOUND` | No approval row for the thread |
| `IN_PROGRESS` | Operation still EXECUTING/PENDING after resume — "not settled — the operation record is the authority" |

The FAILED/UNKNOWN mapping is a documented judgment call:

```python
        if status in ("FAILED", "UNKNOWN"):
            # JUDGMENT (flagged in the task note): the frozen six-value
            # status enum describes what the ENDPOINT did — it executed
            # the approved action exactly once; the OUTCOME truth rides
            # ``operation_status`` (the design's dashboard mapping reads
            # operation_status for the failed/reconciling warnings,
            # design.md's approve-response mapping). The enum has no
            # FAILED/UNKNOWN value by construction, so neither invents a
            # seventh value here.
```

The full flow, claim-first:

```mermaid
sequenceDiagram
    participant OW as openwindow dashboard
    participant API as sentinel /api/v1/execute
    participant DB as SQLite ledgers
    participant G as LangGraph (policy_gate)
    participant T as execute_remediation handler
    participant PA as person-api

    OW->>API: POST {thread_id, approved, approved_by}
    API->>DB: claim_approval (PENDING -> APPROVED/REJECTED WHERE expires_at > now)
    alt claim landed
        API->>G: Command(resume={approved, approved_by, note})
        G->>DB: re-read row — the ROW decides
        G->>T: execute node -> one MCP tool invocation
        T->>DB: write-ahead EXECUTING + attempt row
        T->>PA: POST /api/v1/remediation/{action} (timeout-wrapped)
        T->>DB: finish attempt + guarded settle
        API->>DB: read operation -> outcome
        API-->>OW: 200 {status, operation_status, execution}
    else claim missed
        API->>DB: follow-up read
        API-->>OW: 200 {EXPIRED | ALREADY_DECIDED | NOT_FOUND | IN_PROGRESS}
        Note over API,G: graph is NEVER resumed on a miss
    end
```

## The execute handler transaction (D14)

The handler's contract, from its own docstring (`tools/handlers.py`):

```python
async def execute_remediation(
    inp: ExecuteRemediationIn, deps: ToolDeps
) -> ExecuteToolResult:
    """Execute a whitelisted remediation under an authorizing approval.

    Order (design execute-node contract, D14):
    1. whitelist re-check (defense in depth — the Pydantic Literal guards
       the MCP boundary, but the design pins the whitelist INSIDE this
       handler; a ``model_copy`` bypass or a future unvalidated caller must
       not reach the store). ToolError — and per v5 D1 the write-ahead
       operation row settles REJECTED first (no-op when absent). The set IS
       ``policy._ACTION_WHITELIST`` (v5 D2: one list, policy owns it).
    2. server-side approval re-validation (D4 rule 4): the row decides, not
       the client's claim — existence, executable status, action/target
       match.
    3. operation consult: SUCCEEDED -> ALREADY_SUCCEEDED short-circuit with
       the recorded result; live EXECUTING -> ToolError conflict;
       REJECTED/EXPIRED/ACKNOWLEDGED -> terminal, never resurrected;
       UNKNOWN -> only with a stored ``not_applied`` verdict (never a blind
       retry); PENDING/FAILED -> proceed.
    4. TTL gates FIRST execution only (D4 rule 4: "an expired approval can
       never execute"); the operation record authorizes retries, not the
       approval window (D14's /retry contract: "the approval TTL does not
       gate retries").
    5. write-ahead EXECUTING (guarded transition — a lost race is a
       conflict), then the attempt row (``attempt_no = max+1``).
    6. side-effect POST under ``TOOL_TIMEOUT_SECONDS`` — the only
       timeout-wrapped call in the tool surface: timeout/5xx -> UNKNOWN
       (outcome unproven, reconcile required), definitive pre-effect
       errors (4xx, connect failures) -> FAILED, 2xx -> SUCCEEDED.
    """
```

Step 3's operation consult, in code:

| Operation status | Handler behavior |
|---|---|
| `SUCCEEDED` | `ALREADY_SUCCEEDED` short-circuit with the recorded attempt — idempotent |
| `EXECUTING` | `ToolError` conflict — no second invocation |
| `REJECTED` / `EXPIRED` / `ACKNOWLEDGED` | Terminal — "never resurrected (D14); a re-approved incident is a new analysis, hence a new thread and a new operation" |
| `UNKNOWN` | Proceeds only with a stored `not_applied` verdict; otherwise "operator reconcile required; never blind-retry" |
| `PENDING` / `FAILED` | Proceed (first execution / retry) |
| (row missing) | Refused — "policy_gate owns operation creation (D14); refusing to execute an ungated action" |

### Pre-write refusals settle the write-ahead row

Every refusal before the side effect settles the gate's write-ahead operation row first — "the handler was never invoked: no side effect, no reconciliation needed, so the row's natural terminal status is settled, not UNKNOWN/FAILED" (`_settle_pending_operation`):

```python
    """v5 D1 — settle the gate's write-ahead operation row before a
    PRE-WRITE refusal raises (the handler was never invoked: no side
    effect, no reconciliation needed, so the row's natural terminal
    status is settled, not UNKNOWN/FAILED).

    A single guarded UPDATE keyed by thread_id, ``WHERE status =
    'PENDING'``: a missing row, or one already past PENDING (concurrent
    execution, a prior settle), is a PROVABLE no-op — the guard makes
    every call site safe, including the post-EXECUTING refusals.

    Best effort: a store fault here must never mask the refusal's own
    ToolError (which is the result the gate reports), so it logs a
    warning and moves on. The ledger's crash-window sweep (boot) is the
    backstop for anything this misses."""
```

A store fault mid-transaction is the crash-window class: "the operation stays EXECUTING, the startup sweep (5.1) resolves it to UNKNOWN, and reconciliation proves the outcome — the crash-window class D14 designed for. Never invented, never blind-retried."

### The side-effect POST and its outcome map

The POST to `{PERSON_API_URL}/api/v1/remediation/{action}` is the only timeout-wrapped call in the whole tool surface. The frozen operation fields drive it, not the caller's args — and the shared control token rides when configured (v4 D1):

```python
    # (6) side effect — the frozen operation fields drive the POST, not the
    # caller's args (verified equal by the approval match check). The ONLY
    # timeout-wrapped call in the surface (D14). v4 D1: present the shared
    # control-plane token when configured; unconfigured, no header rides and
    # person-api fail-closes its own side (503) — the chain stays closed.
    url = (
        f"{deps.settings.PERSON_API_URL}/api/v1/remediation/{operation['action']}"
    )
    headers: dict[str, str] = {}
    if deps.settings.CONTROL_TOKEN:
        headers["Authorization"] = f"Bearer {deps.settings.CONTROL_TOKEN}"
```

The outcome map — every fault class gets an honest verdict:

| Fault | Outcome | Rationale (from the code comments) |
|---|---|---|
| 2xx | `SUCCEEDED` | Mutation applied; a non-JSON body degrades to "result unrecorded" |
| 4xx | `FAILED` | "person-api rejected the action" — definitive pre-effect |
| `ConnectError`/`ConnectTimeout` | `FAILED` | "never reached person-api — no side effect occurred" |
| `asyncio.TimeoutError` (the D14 budget) | `UNKNOWN` | "outcome unproven; reconcile required" |
| `httpx.TimeoutException` (read/write/pool, v11 M-1) | `UNKNOWN` | "the request MAY have landed (a read stall means the POST went out)" — never the pre-write verdict |
| 5xx | `UNKNOWN` | "the mutation may have landed; reconciliation proves it" |
| Other transport faults | `UNKNOWN` | "transport fault mid-call — outcome unproven" |

The write-ahead transition is guarded — "a lost race is the conflict path, not a crash":

```python
    # (5) write-ahead EXECUTING — guarded single statement; a lost race is
    # the conflict path, not a crash.
    moved = await transition_operation(
        db, op_id, to_status="EXECUTING",
        from_statuses=("PENDING", "FAILED", "UNKNOWN"),
    )
```

`transition_operation` (`store/operations.py`) stamps `settled_at` for terminal targets and clears it otherwise — "a retry: FAILED -> EXECUTING must un-settle".

## The operation lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING : gate insert-if-absent
    PENDING --> EXECUTING : handler write-ahead
    EXECUTING --> SUCCEEDED : 2xx
    EXECUTING --> FAILED : 4xx / connect failure
    EXECUTING --> UNKNOWN : timeout / 5xx / crash
    PENDING --> REJECTED : gate (row REJECTED at resume) or handler refusal
    PENDING --> EXPIRED : gate defensive path / sweep / claim-miss
    PENDING --> ACKNOWLEDGED : acknowledge endpoint (lockstep)
    FAILED --> EXECUTING : retry (attempt N+1)
    UNKNOWN --> EXECUTING : retry ONLY with not_applied verdict
    UNKNOWN --> SUCCEEDED : reconcile applied=true (the ONLY exit)
    SUCCEEDED --> [*]
    FAILED --> [*]
    REJECTED --> [*]
    EXPIRED --> [*]
    ACKNOWLEDGED --> [*]
```

`UNKNOWN` is deliberately not terminal (`store/operations.py`):

```python
# Terminal operation statuses (settled_at is written; rows are never
# resurrected). UNKNOWN is deliberately NOT terminal: it is retry-eligible
# after reconciliation (D14).
TERMINAL_STATUSES = frozenset(
    {"SUCCEEDED", "FAILED", "REJECTED", "EXPIRED", "ACKNOWLEDGED"}
)
```

The retention prunes respect the same rule — operations key on `settled_at`, "NULL never matches the comparison, so unsettled operations (PENDING/EXECUTING/UNKNOWN) are never pruned; an unproven action must stay visible (D14's trade-off)." Approvals prune on `created_at` with no status guard (an aged PENDING row is pruned too — D4's PENDING protection covers the checkpoint thread, not the row).

## Reconcile: proving the outcome

`POST /api/v1/operations/{operation_id}/reconcile` runs the mutating tool's declared reconcile handler against the authoritative target (`reconcile_core`):

```python
    """D14 operator trigger — runs the mutating tool's declared reconcile
    handler against the authoritative target and records the verdict
    through guarded transitions:

    - ``applied=True`` -> operation UNKNOWN -> SUCCEEDED (settled,
      evidence recorded) — the ONLY path out of UNKNOWN.
    - ``applied=False`` -> stays UNKNOWN but becomes retry-eligible
      (the verdict is stored on the row).
    - ``applied=None`` (target unreachable, state uninterpretable, or no
      declared handler for the action) -> stays UNKNOWN; the dashboard
      flag stands.

    Guards: unknown id -> 404; operation not in UNKNOWN -> 409 with the
    current status (terminal rows are never resurrected — D14's
    guarded-transition philosophy).

    The HTTP endpoint and the CLI's ``reconcile`` subcommand share this
    core (Task 5.4e) — one source of truth for the guarded transitions."""
```

The verdict comes from counter proof — the LIVE monotonic counter against the FROZEN dry-run baseline (`_reconcile_via_counter`):

```python
    """Shared counter-proof reconcile: compare the LIVE monotonic counter
    against the FROZEN dry-run baseline. ``applied=True`` only when the
    counter strictly advanced; ``== baseline`` proves non-application; a
    counter that went BACKWARDS means the target restarted (person-api's
    counters reset to 0) — uninterpretable, ``None``. Unreachable target or
    missing baseline -> ``None``. Never invented proof (F1): the verdict is
    derived from the target's own state, always.

    Returns the ``{applied, evidence}`` shape; the /reconcile endpoint (5.x)
    owns recording the verdict through guarded transitions.
    """
```

| Counter state | Verdict |
|---|---|
| `live > baseline` | `applied=True` |
| `live == baseline` | `applied=False` (proves non-application) |
| `live < baseline` | `None` — target restarted, uninterpretable |
| Target unreachable / payload unusable / no baseline | `None` — verdict undecidable |

One reconcile handler per whitelisted action: `flush_cache` reads `/api/v1/telemetry/cache` (`flush_count` vs `flush_count_before`), `reset_pool` reads `/api/v1/telemetry/pool` (`reset_count` vs `reset_count_before`). The `*_before` baseline was frozen at `build_dry_run` time — "a counter strictly greater than the frozen `*_before` value proves the mutation landed" (person-api's remediation docstring, quoted in the handler).

## Retry: never blind

`POST /api/v1/operations/{operation_id}/retry` re-invokes the FROZEN action through the same in-process handler, writing attempt N+1 under the SAME operation (`retry_core`):

```python
    """D14 operator trigger — re-invokes the FROZEN action through the
    same in-process tool handler (single invocation path, D6), writing
    attempt N+1 under the SAME operation. Store-level re-invocation, NOT
    a graph resume: the thread of a settled operation has already
    terminated.

    Guards (checked HERE, so a refused retry never reaches the handler):
    status FAILED, or UNKNOWN WITH a stored ``not_applied`` verdict; plus
    the authorization check — ``approval_ref`` must point at an
    ``approval_requests`` row in APPROVED/AUTO_APPROVED. The approval TTL
    does NOT gate retries: the operation record authorizes the retry, not
    the approval window (D14). Unknown id -> 404; guard violation -> 409
    with the reason.

    The HTTP endpoint and the CLI's ``retry`` subcommand share this core
    (Task 5.4e) — one source of truth for the guards and the
    re-invocation."""
```

The eligibility guard reads the stored verdict honestly, in both vocabularies (`verdict_not_applied`):

```python
def verdict_not_applied(reconcile_json: str | None) -> bool:
    """True when the operation's stored reconciliation verdict proves the
    mutation did NOT apply (retry-authorized per D14). Accepts both the
    /reconcile endpoint's verdict vocabulary (``"not_applied"``) and the
    handler's raw boolean (``{"applied": false}``) — the guard reads
    whatever 5.x stores, honestly. Public: the /retry endpoint's
    eligibility guard (5.4c) reads it BEFORE invoking the handler."""
```

A retry that fails again is a 200 with the updated record — "not an error" (`RetryResponse` docstring). The handler re-validates everything server-side inside the invocation, so the endpoint's guards are a fast refusal path, not the security boundary.

## The approval sweep: no orphaned checkpoints

The disease the sweep cures (`approval_sweep.py` module docstring):

```python
"""The approval sweep — settle expired rows, recover parked threads
(approval-expiry-settlement D1/D3).

The disease this cures: an approval row's TTL passing settles NOTHING on
its own. The claim SQL can never land post-TTL (``expires_at > now``), the
claim-miss paths resume nothing, and the thread stays parked at the gate's
interrupt forever — an orphaned checkpoint, an incident stuck at NEW, a
dashboard that never tells the truth about the incident's end. The only
writers that could resume a thread are the execute endpoint (claims a LIVE
row — impossible post-TTL) and acknowledge (explicitly never resumes).

The cure is a resumer, NOT a second lifecycle writer (D1's rejected
alternatives): the sweep resumes a settled thread with a synthetic
negative decision, and everything downstream is existing behavior — the
gate's defensive path (graph/nodes.py) reads the ROW, sees a
non-APPROVED/REJECTED status, expires the operation (guarded transition),
and routes to finalize. The sweep never decides; the row decides, exactly
as on every other path.
"""
```

Two passes per run:

| Pass | Scope | Action |
|---|---|---|
| 1. SETTLE | PENDING rows past TTL (`expires_at <= now` — the claim's own clock boundary) | Mark the row EXPIRED, guarded-transition the operation EXPIRED. A concurrent claim that lands first moves the row out of PENDING — the sweep leaves it alone |
| 2. RECOVER | EXPIRED and ACKNOWLEDGED rows whose thread still shows a pending interrupt (`aget_state`) | Resume with a synthetic negative decision; terminal threads are skipped; a raising resume is logged and the sweep continues |

The synthetic decision's identity is explicit — not a human, not a claim:

```python
# The synthetic decision's identity (design D1). NOT a human, NOT a claim —
# the row's terminal status is what the gate reads; this only satisfies
# ApprovalDecision's shape at the interrupt boundary.
SWEEP_DECISION_BY = "system:approval-sweep"
```

Idempotence is structural: "pass 2 selects on ROW status and the checkpoint question, never on sweep history — a re-run finds nothing to settle (no PENDING past TTL remains) and nothing parked (resumed threads ran to END)."

The sweep runs at startup (in the lifespan, before serving) and periodically (`_approval_sweep_loop`):

```python
    """The periodic approval sweep (approval-expiry-settlement D3). Sleep
    FIRST — the startup pass already ran in lifespan, so a fresh boot does
    not double-sweep. Catch-all per pass: a raising sweep is logged and the
    loop continues — a background task exception must never take the app
    down (design, Risks). CancelledError is BaseException: the sweep's
    per-row guards never swallow it, so shutdown cancellation reaps cleanly.
    """
```

The period is `APPROVAL_SWEEP_INTERVAL_SECONDS` (default 60); `<= 0` disables the periodic task — "an operator opt-out, not a boot error: unlike the halving floor, disabling the timer degrades latency, never correctness" (`config.py`).

## Acknowledge: the third terminal

`POST /api/v1/approvals/{thread_id}/acknowledge` records that the operator handled the incident manually WITHOUT approving execution (`acknowledge_core`):

```python
    """Task 5.4d (review round F3) — records that the operator handled the
    incident manually ("already fixed / not worth it") WITHOUT approving
    execution: the same guarded conditional claim as the execute endpoint,
    but the narrower third-terminal writer (D9) — it can only move a row to
    ACKNOWLEDGED and has no execution semantics.

    Claim landing: ``decided_at``/``approved_by``/``note`` written, and the
    operation (if the gate created one — it always does, before the approval
    row) moves PENDING -> ACKNOWLEDGED in lockstep. Claim miss: one
    follow-up read disambiguates NOT_FOUND / EXPIRED (PENDING past TTL —
    settled via the same guarded marking the execute helper uses) /
    ALREADY_DECIDED (the row's current status rides in the detail).

    It NEVER resumes the graph — the interrupted thread stays parked in the
    checkpointer until the approval sweep recovers it
    (approval-expiry-settlement; the sweep is the ONLY resumer of settled
    rows) — and NEVER writes incident status:
    the graph's execute node is the sole incident-status writer (D9).
    """
```

The lockstep operation transition is the one place acknowledge touches the second ledger: `transition_operation(db, op["operation_id"], to_status="ACKNOWLEDGED", from_statuses=("PENDING",))`.

## The crash-window sweep

Boot resolves the ambiguity class a timeout creates (`store/operations.py`):

```python
async def sweep_crash_window(db: aiosqlite.Connection) -> tuple[int, int]:
    """Startup sweep (D14): operations left ``EXECUTING`` at boot — the
    process died mid-side-effect — become ``UNKNOWN``: the same ambiguity
    class as a timeout, resolved by the same reconciliation path, never by
    blind retry. Attempts left ``STARTED`` sweep to ``UNKNOWN`` too: only the
    invocation that opened an attempt can finish it, so a STARTED attempt at
    boot is by definition an unproven outcome (mirrors the timeout path,
    which records UNKNOWN on BOTH attempt and operation).

    ``UNKNOWN`` is not terminal, so ``settled_at`` stays NULL (a raw
    statement here is safe: ``transition_operation`` clears ``settled_at``
    on every non-terminal transition, so an EXECUTING row's ``settled_at``
    is already NULL). Returns ``(operations_swept, attempts_swept)``.
    """
```

## The incident-status write (the only cross-service write)

On operation success, the execute node writes openwindow's incident to `EXECUTED` — the graph's only incident-status write (`graph/nodes.py`):

```python
    async def _openwindow_incident_executed(incident_id: str) -> None:
        """The ONLY incident-status write in the graph (single writer —
        D9's philosophy across services) via openwindow's guarded route
        (Task 5.5): NEW|APPROVED -> EXECUTED; idempotent 200 on EXECUTED;
        409/404 otherwise. Non-200 / transport failure -> warning log,
        never a graph failure: a tracker display write must not fail a real
        execution. No retry (status-checked, no retry)."""
```

> Note: the docstring's `NEW|APPROVED` vocabulary is stale — sentinel-ops-v6 removed `APPROVED` from openwindow's `Incident.Status` (only `NEW`/`EXECUTED` remain; decisions live on Sentinel's approval row). The actual guarded route (`apps/openwindow/openwindow/incidents/views.py::update_incident_status`) accepts only `{"status": "EXECUTED"}`: `NEW -> EXECUTED` (200), already-`EXECUTED` idempotent 200, unknown id 404, any other body 400. The node's behavior (treat any non-200 as a warning) is correct regardless.

The node only fires this write on success outcomes:

```python
        if (
            state.incident_id is not None
            and result.status in ("EXECUTED", "ALREADY_SUCCEEDED")
        ):
            # Operation success -> incident EXECUTED. FAILED/UNKNOWN write
            # NOTHING to the incident (Incident.Status has no such values —
            # the operation record tracks the outcome, D14).
            await _openwindow_incident_executed(state.incident_id)
```

## The control-plane trust boundary

Every mutator route gates on `require_control_token` (`api.py`) — analyze, execute, acknowledge, reconcile, retry:

```python
def require_control_token(request: Request) -> None:
    """v4 D1/D2 — the control-plane trust boundary, one dependency gating
    every mutator route (analyze, the approval execute/acknowledge routes,
    operation reconcile/retry). The shared secret (``CONTROL_TOKEN`` <-
    env ``SENTINEL_CONTROL_TOKEN``) rides ``Authorization: Bearer <token>``.

    Fail-closed and visible: an unconfigured server answers **503** naming
    the missing env var — a misconfiguration must never masquerade as a
    caller problem (a silent 401 would); a missing or mismatched credential
    answers **401**. The comparison is constant-time over UTF-8 bytes:
    ``hmac.compare_digest`` raises TypeError on non-ASCII ``str`` (which
    would 500 — the never-5xx posture forbids it), so both sides encode.
    Read-only GETs never consult the token. Route-level (not per-signature)
    so the check runs BEFORE body validation — an unauthenticated caller
    never learns the schema."""
```

| Condition | Answer |
|---|---|
| `SENTINEL_CONTROL_TOKEN` unset on the server | 503 naming the env var |
| Missing/malformed `Authorization: Bearer` header | 401 |
| Token mismatch | 401 |
| Read-only GET | Never consulted |

The same token fronts person-api's remediation endpoints (the handler presents it as `Bearer` when configured; unconfigured, "person-api fail-closes its own side (503) — the chain stays closed"). See [configuration.md](../reference/configuration.md) for the env var reference.

## Endpoint reference

| Endpoint | Token | Shared core | CLI twin |
|---|---|---|---|
| `POST /api/v1/analyze` | Yes | graph entry | `analyze` |
| `POST /api/v1/execute` | Yes | `compose_execute_decision` | — |
| `POST /api/v1/approvals/{thread_id}/acknowledge` | Yes | `acknowledge_core` | `acknowledge` |
| `POST /api/v1/operations/{operation_id}/reconcile` | Yes | `reconcile_core` | `reconcile` |
| `POST /api/v1/operations/{operation_id}/retry` | Yes | `retry_core` | `retry` |
| `GET /api/v1/approvals` | No | — | — |
| `GET /api/v1/operations`, `/operations/{id}` | No | — | — |
| `GET /api/v1/executions` | No | — | — |

The cores are shared between HTTP and CLI by construction — "one source of truth" appears verbatim in all three core docstrings. Operations detail: [scripts-and-operations.md](../reference/scripts-and-operations.md).

## Where to learn more

| Topic | Doc |
|---|---|
| How a decision becomes APPROVAL_REQUIRED (the table) | [policy-gate.md](policy-gate.md) |
| Node wiring, interrupt mechanics, durability | [rca-pipeline.md](rca-pipeline.md) |
| The reconcile baseline's origin (`build_dry_run`) | [knowledge-base.md](knowledge-base.md), [rca-pipeline.md](rca-pipeline.md) |
| CLI commands + operations queries | [scripts-and-operations.md](../reference/scripts-and-operations.md) |
| Dashboard consumption of these endpoints | [openwindow.md](../services/openwindow.md) |
| `SENTINEL_CONTROL_TOKEN` + all env knobs | [configuration.md](../reference/configuration.md) |
| Design rationale (D4, D9, D14) | [architecture.md](../dev/architecture.md) |