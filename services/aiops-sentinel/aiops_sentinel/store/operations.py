"""Operation-record access — complete CRUD for the D14 operation lifecycle.

Task 4.1 landed the execute-path subset (insert-if-absent, guarded
transitions, attempt writes); Task 5.1 completed it: the read-endpoint list
queries (this module owns BOTH tables — there is no separate
``executions.py``; D14's operations + execution_attempts pair replaces v1's
single-table shape), the startup crash-window sweep, the retention prunes,
and the D4 checkpoint-thread prune.

Contract pins honored here:
- insert-if-absent is ``ON CONFLICT(thread_id) DO NOTHING`` — never
  ``DO UPDATE``: the gate (5.3) re-executes idempotently and the immutable
  action-definition fields are written once, never updated (D14).
- Status transitions are guarded single statements
  (``UPDATE ... WHERE operation_id = ? AND status IN (allowed)``) — the D4
  status-checked-write philosophy; a transition that does not land returns
  False and the caller treats it as a conflict (D14's idempotency-conflict
  path). Terminal rows are never resurrected.
- ``settled_at`` is written only for terminal statuses and CLEARED on any
  non-terminal transition (a retry: FAILED -> EXECUTING must un-settle).
- The retention prune keys operations on ``settled_at`` — NULL never matches
  the comparison, so unsettled operations (PENDING/EXECUTING/UNKNOWN) are
  never pruned; an unproven action must stay visible (D14's trade-off).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import aiosqlite

from .db import parse_utc, utc_days_ago_text, utc_now_text

if TYPE_CHECKING:
    from langgraph.checkpoint.base import BaseCheckpointSaver

# Terminal operation statuses (settled_at is written; rows are never
# resurrected). UNKNOWN is deliberately NOT terminal: it is retry-eligible
# after reconciliation (D14).
TERMINAL_STATUSES = frozenset(
    {"SUCCEEDED", "FAILED", "REJECTED", "EXPIRED", "ACKNOWLEDGED"}
)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


async def insert_operation_if_absent(
    db: aiosqlite.Connection,
    *,
    thread_id: str,
    incident_fp: str,
    service: str,
    action: str,
    target: str,
    risk_class: str,
    dry_run_json: str,
    model: str,
    approval_ref: str,
    operation_id: str | None = None,
    idempotency_key: str | None = None,
    trace_id: str | None = None,
    evidence_json: str | None = None,
    status: str = "PENDING",
    created_at: str | None = None,
    decided_at: str | None = None,
) -> tuple[bool, str]:
    """Insert-if-absent keyed on thread_id (D4 rule 1 extended to D14).

    Returns ``(inserted, operation_id)`` — when a row already existed the
    existing operation_id is returned unchanged (replays resolve to the same
    operation, D14). ``idempotency_key`` defaults to the operation id.
    """
    op_id = operation_id or _new_id("op")
    cur = await db.execute(
        """
        INSERT INTO operations
            (operation_id, idempotency_key, thread_id, incident_fp, service,
             action, target, risk_class, dry_run_json, model, approval_ref,
             evidence_json, status, trace_id, created_at, decided_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(thread_id) DO NOTHING
        """,
        (
            op_id, idempotency_key or op_id, thread_id, incident_fp, service,
            action, target, risk_class, dry_run_json, model, approval_ref,
            evidence_json, status, trace_id,
            created_at or utc_now_text(), decided_at,
        ),
    )
    await db.commit()
    if cur.rowcount == 1:
        return True, op_id
    existing = await get_operation_by_thread(db, thread_id)
    return False, existing["operation_id"] if existing else op_id


async def get_operation(db: aiosqlite.Connection, operation_id: str) -> dict | None:
    cur = await db.execute(
        "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def get_operation_by_thread(
    db: aiosqlite.Connection, thread_id: str
) -> dict | None:
    cur = await db.execute(
        "SELECT * FROM operations WHERE thread_id = ?", (thread_id,)
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def transition_operation(
    db: aiosqlite.Connection,
    operation_id: str,
    *,
    to_status: str,
    from_statuses: tuple[str, ...],
) -> bool:
    """Guarded single-statement transition. Returns True only when the row
    was in ``from_statuses`` and moved. ``settled_at`` is stamped for
    terminal targets and cleared otherwise (retry un-settles)."""
    now = utc_now_text() if to_status in TERMINAL_STATUSES else None
    placeholders = ",".join("?" for _ in from_statuses)
    cur = await db.execute(
        f"""
        UPDATE operations
           SET status = ?, settled_at = ?
         WHERE operation_id = ? AND status IN ({placeholders})
        """,
        (to_status, now, operation_id, *from_statuses),
    )
    await db.commit()
    return cur.rowcount == 1


async def open_attempt(
    db: aiosqlite.Connection,
    *,
    operation_id: str,
    thread_id: str,
    mode: str,
) -> dict:
    """Open a STARTED attempt row — ``attempt_no`` is max+1 for the
    operation (1-based, D14). Returns the new row as a dict."""
    cur = await db.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) AS n FROM execution_attempts "
        "WHERE operation_id = ?",
        (operation_id,),
    )
    row = await cur.fetchone()
    attempt_no = int(row["n"]) + 1
    attempt_id = _new_id("att")
    started_at = utc_now_text()
    await db.execute(
        """
        INSERT INTO execution_attempts
            (attempt_id, operation_id, attempt_no, thread_id, mode, status,
             started_at)
        VALUES (?, ?, ?, ?, ?, 'STARTED', ?)
        """,
        (attempt_id, operation_id, attempt_no, thread_id, mode, started_at),
    )
    await db.commit()
    return {
        "attempt_id": attempt_id,
        "operation_id": operation_id,
        "attempt_no": attempt_no,
        "thread_id": thread_id,
        "mode": mode,
        "status": "STARTED",
        "started_at": started_at,
        "finished_at": None,
        "duration_ms": None,
        "result_json": None,
        "error": None,
        "trace_id": None,
        "request_id": None,
        "roi_json": None,
    }


async def finish_attempt(
    db: aiosqlite.Connection,
    attempt_id: str,
    *,
    status: str,
    result: dict | None = None,
    error: str | None = None,
    duration_ms: int | None = None,
) -> None:
    await db.execute(
        """
        UPDATE execution_attempts
           SET status = ?, finished_at = ?, result_json = ?, error = ?,
               duration_ms = ?
         WHERE attempt_id = ?
        """,
        (
            status, utc_now_text(),
            json.dumps(result) if result is not None else None,
            error, duration_ms, attempt_id,
        ),
    )
    await db.commit()


async def last_attempt(
    db: aiosqlite.Connection, operation_id: str
) -> dict | None:
    cur = await db.execute(
        "SELECT * FROM execution_attempts WHERE operation_id = ? "
        "ORDER BY attempt_no DESC LIMIT 1",
        (operation_id,),
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def write_reconcile(
    db: aiosqlite.Connection, operation_id: str, *, verdict: dict
) -> int:
    """tasks.md 5.4 — the reconcile writer (the DDL has carried
    ``reconcile_json``/``reconciled_at`` since Task 1.2; this is their
    first writer). Stores the reconciliation handler's full verdict dict
    (``{"applied": bool | None, "evidence": {...}}``) and the reconcile
    time. Does NOT touch ``status`` — the caller transitions the operation
    through :func:`transition_operation` (guarded: only the reconcile
    endpoint may move UNKNOWN -> SUCCEEDED, and only on applied=True), so
    the settle path keeps one writer pattern. Returns the rowcount (0 =
    unknown operation id)."""
    cur = await db.execute(
        "UPDATE operations SET reconcile_json = ?, reconciled_at = ? "
        "WHERE operation_id = ?",
        (json.dumps(verdict), utc_now_text(), operation_id),
    )
    await db.commit()
    return cur.rowcount


async def attempt_count(db: aiosqlite.Connection, operation_id: str) -> int:
    cur = await db.execute(
        "SELECT COUNT(*) AS n FROM execution_attempts WHERE operation_id = ?",
        (operation_id,),
    )
    row = await cur.fetchone()
    return int(row["n"])


def attempt_record(operation: dict, attempt: dict) -> dict:
    """Merge an attempt row with its operation's immutable fields into the
    ExecutionRecord shape the execute node validates (D14: the attempt row
    the tool wrote inside its operation transaction — the node never
    re-reads the store). incident_fp/action/target/model come from the
    operation; dry_run is the frozen operations.dry_run_json, never a
    caller-supplied payload."""
    return {
        "execution_id": attempt["attempt_id"],
        "operation_id": attempt["operation_id"],
        "attempt_no": attempt["attempt_no"],
        "thread_id": attempt["thread_id"],
        "incident_fp": operation["incident_fp"],
        "action": operation["action"],
        "target": operation["target"],
        "mode": attempt["mode"],
        "status": attempt["status"],
        "dry_run": json.loads(operation["dry_run_json"]),
        "result": json.loads(attempt["result_json"]) if attempt["result_json"] else None,
        "model": operation["model"],
        "trace_id": attempt["trace_id"],
        "request_id": attempt["request_id"],
        "started_at": attempt["started_at"],
        "finished_at": attempt["finished_at"],
        "duration_ms": attempt["duration_ms"],
    }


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
    cur = await db.execute(
        "UPDATE operations SET status = 'UNKNOWN' WHERE status = 'EXECUTING'"
    )
    operations = cur.rowcount
    cur = await db.execute(
        "UPDATE execution_attempts SET status = 'UNKNOWN' "
        "WHERE status = 'STARTED'"
    )
    attempts = cur.rowcount
    await db.commit()
    return operations, attempts


async def list_operations(
    db: aiosqlite.Connection, *, statuses: tuple[str, ...] | None = None
) -> list[dict]:
    """Operation rows newest first (the dashboard's execution history reads
    them newest-first, Interfaces). ``statuses`` filters the row set — the
    reconciliation queue polls ``?status=UNKNOWN``; None = every row."""
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        cur = await db.execute(
            f"SELECT * FROM operations "
            f"WHERE status IN ({placeholders}) ORDER BY created_at DESC",
            statuses,
        )
    else:
        cur = await db.execute(
            "SELECT * FROM operations ORDER BY created_at DESC"
        )
    return [dict(r) for r in await cur.fetchall()]


async def list_operations_with_summaries(
    db: aiosqlite.Connection, *, statuses: tuple[str, ...] | None = None
) -> list[dict]:
    """``operations`` rows newest first with the list endpoint's attempt
    summary joined in ONE query (tasks.md 5.4a): ``attempt_count`` (grouped
    subquery — never N+1) and ``mode`` — the AUTHORIZING approval row's
    mode via ``approval_ref`` (the approval_requests column vocabulary
    ``auto``/``approval``; the dashboard's execution history renders it
    without a second round-trip). ``statuses`` filters the row set; None =
    every row. The approvals join is a LEFT JOIN: an operation whose
    approval row is somehow absent stays visible with ``mode`` None rather
    than vanishing from the history."""
    summary_cols = (
        "(SELECT COUNT(*) FROM execution_attempts a "
        " WHERE a.operation_id = o.operation_id) AS attempt_count, "
        "ar.mode AS approval_mode "
    )
    join = "FROM operations o LEFT JOIN approval_requests ar " \
           "ON ar.thread_id = o.approval_ref "
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        cur = await db.execute(
            f"SELECT o.*, {summary_cols}{join}"
            f"WHERE o.status IN ({placeholders}) "
            "ORDER BY o.created_at DESC",
            statuses,
        )
    else:
        cur = await db.execute(
            f"SELECT o.*, {summary_cols}{join} ORDER BY o.created_at DESC"
        )
    return [dict(r) for r in await cur.fetchall()]


async def list_attempts(
    db: aiosqlite.Connection, operation_id: str
) -> list[dict]:
    """All attempts of one operation, oldest first — the full attempt list
    GET /api/v1/operations/{operation_id} renders."""
    cur = await db.execute(
        "SELECT * FROM execution_attempts WHERE operation_id = ? "
        "ORDER BY attempt_no ASC",
        (operation_id,),
    )
    return [dict(r) for r in await cur.fetchall()]


async def list_execution_rows(
    db: aiosqlite.Connection,
    *,
    status: str | None = None,
    since: str | None = None,
    operation_id: str | None = None,
) -> list[dict]:
    """``execution_attempts`` JOIN ``operations`` — one row per actual
    handler invocation, the shape GET /api/v1/executions renders (the frozen
    v1 field set + additive; the join supplies incident_fp/action/target/
    model from the operation — attempts carry mode/trace/request/duration).
    Optional filters: ``status`` (attempt-level), ``since`` (started_at >=),
    ``operation_id``. Newest first."""
    clauses: list[str] = []
    params: list[str] = []
    if status:
        clauses.append("a.status = ?")
        params.append(status)
    if since:
        clauses.append("a.started_at >= ?")
        params.append(since)
    if operation_id:
        clauses.append("a.operation_id = ?")
        params.append(operation_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    cur = await db.execute(
        f"""
        SELECT a.*, o.incident_fp, o.action, o.target, o.model
          FROM execution_attempts a
          JOIN operations o ON o.operation_id = a.operation_id
        {where}
         ORDER BY a.started_at DESC, a.attempt_no DESC
        """,
        params,
    )
    return [dict(r) for r in await cur.fetchall()]


async def prune_attempts(
    db: aiosqlite.Connection, *, retention_days: int
) -> int:
    """Retention prune (Data Storage DDL comment): ``DELETE WHERE started_at
    < now - SENTINEL_EXECUTION_RETENTION_DAYS``. Returns rows deleted."""
    cutoff = utc_days_ago_text(retention_days)
    cur = await db.execute(
        "DELETE FROM execution_attempts WHERE started_at < ?", (cutoff,)
    )
    await db.commit()
    return cur.rowcount


async def prune_operations(
    db: aiosqlite.Connection, *, retention_days: int
) -> int:
    """Retention prune (Data Storage DDL comment): ``DELETE WHERE settled_at
    < now - SENTINEL_EXECUTION_RETENTION_DAYS`` — operations keyed on
    ``settled_at``, not age-of-creation. NULL ``settled_at`` never matches
    the comparison, so unsettled operations (PENDING/EXECUTING/UNKNOWN) are
    never pruned: an unproven action must stay visible (D14). A settled row
    older than the window is history nobody polls — delete it. Returns rows
    deleted."""
    cutoff = utc_days_ago_text(retention_days)
    cur = await db.execute(
        "DELETE FROM operations WHERE settled_at < ?", (cutoff,)
    )
    await db.commit()
    return cur.rowcount


async def prune_checkpoint_threads(
    db: aiosqlite.Connection,
    saver: BaseCheckpointSaver,
    *,
    days: int,
) -> int:
    """D4 thread retention (``SENTINEL_THREAD_RETENTION_DAYS``): startup
    prunes checkpoint threads, bounding per-thread checkpoint growth.

    Rule (D4): a thread whose approval row is settled (status != PENDING)
    and older than the window drops via ``saver.adelete_thread``; a PENDING
    thread is NEVER pruned — a live human decision, and restart-resume
    covers it; a thread with NO approval row at all (crashed before the
    gate) is pruned on the same age basis, from its own latest checkpoint
    ``ts`` — it can never resume into a decision.

    Two SDK pins: the prune runs AFTER the startup ``saver.setup()`` —
    ``adelete_thread`` never self-setups (langgraph#8549); and the ASYNC
    variant is the only safe one — the sync ``delete_thread`` raises
    ``InvalidStateError`` when called from the event-loop thread (verified
    in the installed aio.py).

    Returns the number of threads pruned (``adelete_thread`` calls — a
    thread with a settled aged row but no checkpoints is a harmless no-op
    delete).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # Latest checkpoint ts per thread — the age basis for rowless threads.
    # ts is an offset-bearing ISO string (pregel writes
    # datetime.now(timezone.utc).isoformat()), so compare parsed datetimes,
    # never lexicographically against the Z-format cutoff.
    latest_ts: dict[str, datetime] = {}
    async for tup in saver.alist(None):
        thread_id = tup.config["configurable"]["thread_id"]
        ts_text = tup.checkpoint.get("ts")
        if ts_text is None:
            continue
        try:
            ts = parse_utc(ts_text)
        except ValueError:
            continue
        if thread_id not in latest_ts or ts > latest_ts[thread_id]:
            latest_ts[thread_id] = ts
    # Approval rows decide settled-vs-PENDING; their created_at is the age
    # basis for threads that have one.
    cur = await db.execute(
        "SELECT thread_id, status, created_at FROM approval_requests"
    )
    rows = {r["thread_id"]: dict(r) for r in await cur.fetchall()}
    deleted = 0
    for thread_id in sorted(set(latest_ts) | set(rows)):
        row = rows.get(thread_id)
        if row is not None:
            if row["status"] == "PENDING":
                continue  # D4: never prune a live human decision
            age_basis = parse_utc(row["created_at"])
        else:
            age_basis = latest_ts.get(thread_id)
            if age_basis is None:
                continue  # no row and no provable checkpoint age — keep
        if age_basis < cutoff:
            await saver.adelete_thread(thread_id)
            deleted += 1
    return deleted