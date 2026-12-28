"""Approval-row access — complete CRUD for the approvals lifecycle (D9/D14).

Task 4.1 landed the execute-path subset (get/insert-if-absent); Task 5.1
completed it: list queries, the guarded decision claim, the EXPIRED marking,
and the retention prune. The gate (5.3) remains the sole writer of
PENDING/AUTO_APPROVED rows; the /api/v1/execute claim is the sole writer of
APPROVED/REJECTED decisions and the acknowledge endpoint the sole writer of
ACKNOWLEDGED — this module provides the statements, the endpoints compose
them (D9's writer split).

Contract pins honored here:
- insert-if-absent is ``ON CONFLICT(thread_id) DO NOTHING`` — never
  ``DO UPDATE`` (a DO UPDATE would reset ``expires_at`` on resume and
  resurrect decided rows — the rejected probe finding, Task 5.1's -v).
- The decision claim is ONE conditional statement whose WHERE carries the
  TTL (``status='PENDING' AND expires_at > now``) — expiry is enforced by
  the claim itself against the DB row, never against the checkpoint or
  in-memory state (D4 rule 3).
- Every mutating statement is guarded (status-checked) and single; a
  transition that does not land returns False and the caller treats it as
  the conflict/outcome it is. Tests seed rows through the same insert
  helper the gate uses.
"""

from __future__ import annotations

import aiosqlite

from .db import utc_days_ago_text, utc_now_text

# Statuses that authorize execution (D4 rule 4 / D8: AUTO mode synthesizes
# AUTO_APPROVED, so every decided-and-authorizable row is one of these).
EXECUTABLE_STATUSES = ("APPROVED", "AUTO_APPROVED")


async def get_approval(db: aiosqlite.Connection, thread_id: str) -> dict | None:
    """Fetch one approval row as a dict, or None when absent."""
    cur = await db.execute(
        "SELECT * FROM approval_requests WHERE thread_id = ?", (thread_id,)
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def insert_approval_if_absent(
    db: aiosqlite.Connection,
    *,
    thread_id: str,
    incident_fp: str,
    service: str,
    action: str,
    target: str,
    risk_class: str,
    confidence: float,
    mode: str,
    status: str,
    trace_id: str | None = None,
    created_at: str | None = None,
    expires_at: str | None = None,
    decided_at: str | None = None,
    approved_by: str | None = None,
    note: str | None = None,
) -> bool:
    """Insert-if-absent on thread_id (D4 rule 1). Returns True when THIS call
    inserted the row, False when a row already existed (unchanged)."""
    cur = await db.execute(
        """
        INSERT INTO approval_requests
            (thread_id, incident_fp, service, action, target, risk_class,
             confidence, mode, status, trace_id, created_at, expires_at,
             decided_at, approved_by, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(thread_id) DO NOTHING
        """,
        (
            thread_id, incident_fp, service, action, target, risk_class,
            confidence, mode, status, trace_id,
            created_at or utc_now_text(), expires_at, decided_at,
            approved_by, note,
        ),
    )
    await db.commit()
    return cur.rowcount == 1


async def set_approval_incident_id(
    db: aiosqlite.Connection, thread_id: str, incident_id: str
) -> bool:
    """Persist the gate's pre-interrupt ingest push id on the approval row
    (v3 D3). Guarded: ``WHERE incident_id IS NULL`` — the push fires at most
    once per thread (the node-entry replay guard), and a guarded write keeps
    the row's history monotonic like every other transition here. Returns
    True when THIS call wrote the id."""
    cur = await db.execute(
        "UPDATE approval_requests SET incident_id = ? "
        "WHERE thread_id = ? AND incident_id IS NULL",
        (incident_id, thread_id),
    )
    await db.commit()
    return cur.rowcount == 1


async def list_approvals(
    db: aiosqlite.Connection, *, statuses: tuple[str, ...] | None = None
) -> list[dict]:
    """Approval rows for the list endpoint, oldest first — GET
    /api/v1/approvals orders by ``created_at`` ASC (Interfaces).
    ``statuses`` filters the row set (the endpoint's comma-separated
    ``?status=`` list, default PENDING applied by the caller); None =
    every row."""
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        cur = await db.execute(
            f"SELECT * FROM approval_requests "
            f"WHERE status IN ({placeholders}) ORDER BY created_at ASC",
            statuses,
        )
    else:
        cur = await db.execute(
            "SELECT * FROM approval_requests ORDER BY created_at ASC"
        )
    return [dict(r) for r in await cur.fetchall()]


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
    resumed."""
    now = now_text or utc_now_text()
    cur = await db.execute(
        """
        UPDATE approval_requests
           SET status = ?, decided_at = ?, approved_by = ?, note = ?
         WHERE thread_id = ? AND status = 'PENDING' AND expires_at > ?
        """,
        (to_status, now, approved_by, note, thread_id, now),
    )
    await db.commit()
    return cur.rowcount == 1


async def expire_pending_approval(
    db: aiosqlite.Connection, thread_id: str, now_text: str | None = None
) -> bool:
    """Guarded EXPIRED marking for a PENDING row past its TTL. Reached when
    the claim missed AND the follow-up read still finds the row PENDING —
    with a single decision writer the clock only moves forward between the
    two, so a PENDING miss is necessarily an expired row. Settles the row
    (``decided_at`` stamped — now retention-prunable and D4 thread-prunable);
    the caller moves the operation EXPIRED through
    ``operations.transition_operation``. Returns True when THIS call marked
    it — a concurrent claim would have moved the row out of PENDING first.
    """
    now = now_text or utc_now_text()
    cur = await db.execute(
        """
        UPDATE approval_requests
           SET status = 'EXPIRED', decided_at = ?
         WHERE thread_id = ? AND status = 'PENDING' AND expires_at <= ?
        """,
        (now, thread_id, now),
    )
    await db.commit()
    return cur.rowcount == 1


async def list_expired_pending_approvals(
    db: aiosqlite.Connection, *, now_text: str | None = None
) -> list[dict]:
    """PENDING rows past their TTL — the sweep's settle scope
    (approval-expiry-settlement task 1.3). The boundary MATCHES the claim's
    own clock comparison: the claim lands on ``expires_at > now``, so
    ``expires_at == now`` is already a claim miss — the sweep settles on
    ``expires_at <= now``. APPROVED/REJECTED/AUTO_APPROVED/ACKNOWLEDGED/
    EXPIRED rows are never selected (status-pinned WHERE)."""
    now = now_text or utc_now_text()
    cur = await db.execute(
        "SELECT * FROM approval_requests "
        "WHERE status = 'PENDING' AND expires_at <= ? ORDER BY created_at ASC",
        (now,),
    )
    return [dict(r) for r in await cur.fetchall()]


async def list_thread_recovery_candidates(
    db: aiosqlite.Connection,
) -> list[dict]:
    """Terminal-but-decided rows whose thread may still be parked at the
    gate interrupt — the sweep's recover scope (D6): EXPIRED (settled by
    the claim-miss path, the sweep itself, or a past life) AND ACKNOWLEDGED
    (``acknowledge_core`` explicitly leaves the graph parked — skipping it
    would mint new zombies). Whether the thread IS parked is the checkpoint
    question, answered by the caller via ``aget_state``; this query only
    scopes the rows. APPROVED/REJECTED rows are deliberately absent: their
    resumes are owned by the execute endpoint's claim path."""
    cur = await db.execute(
        "SELECT * FROM approval_requests "
        "WHERE status IN ('EXPIRED', 'ACKNOWLEDGED') ORDER BY created_at ASC"
    )
    return [dict(r) for r in await cur.fetchall()]


async def prune_approvals(
    db: aiosqlite.Connection, *, retention_days: int
) -> int:
    """Retention prune (Data Storage DDL comment): ``DELETE WHERE created_at
    < now - SENTINEL_EXECUTION_RETENTION_DAYS``. Literal reading — NO status
    guard: an aged PENDING row is pruned too. D4's PENDING protection covers
    the checkpoint THREAD, not the row; the row prune bounds that protection
    (after the row ages out, the thread takes the no-row path of the D4
    thread prune). Returns the number of rows deleted."""
    cutoff = utc_days_ago_text(retention_days)
    cur = await db.execute(
        "DELETE FROM approval_requests WHERE created_at < ?", (cutoff,)
    )
    await db.commit()
    return cur.rowcount