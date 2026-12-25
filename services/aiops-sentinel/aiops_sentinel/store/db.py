"""SQLite foundation (design Data Storage).

One SQLite file per sentinel instance: ``state/sentinel.sqlite`` (WAL mode;
gitignored; single connection via :func:`open_store`). The LangGraph
checkpoint tables are NOT created here — they are SDK-owned and created by
``saver.setup()`` at startup (Task 4.2), which must run before any retention
prune (langgraph#8549).

Migration policy: plain ``CREATE TABLE IF NOT EXISTS`` statements, run at
startup if absent — no migration framework (v1 lesson: schema is young,
DDL-in-code is honest). Escape hatch: the first column change bumps
``PRAGMA user_version`` and adds an explicit ALTER TABLE migration guarded
by it — CREATE TABLE IF NOT EXISTS silently skips changed DDL, so it cannot
evolve a table on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

# The app's five tables: the RAG pair (D5, Task 5.2) + the operations trio
# (D4/D9/D14). The LangGraph checkpoint tables are SDK-owned (saver.setup()).
_APP_DDL = """
-- D5: rag_docs + rag_chunks (design Data Storage DDL, verbatim). FTS5 with
-- the porter+unicode61 composite tokenizer (host sqlite 3.51.0, probe-
-- verified). The index is rebuilt wholesale per source when any content_hash
-- changes — drop-and-reinsert beats incremental diffing at this scale.
CREATE TABLE IF NOT EXISTS rag_docs (
    doc_id      TEXT PRIMARY KEY,              -- stable slug: runbook filename,
                                               --   chaos scenario name, or
                                               --   incident:{fingerprint}
    source_kind TEXT NOT NULL CHECK (source_kind IN
                   ('runbook','chaos_signature','incident_resolution')),
    content_hash TEXT NOT NULL,                -- sha256 of source; staleness check
    indexed_at   TEXT NOT NULL                 -- ISO-8601 UTC
);

CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks USING fts5(
    chunk_id   UNINDEXED,                      -- sha256(doc_id+section+body)[:16]
    doc_id     UNINDEXED,
    section    UNINDEXED,
    body,                                       -- ranked text
    meta_json  UNINDEXED,                      -- frontmatter, symptom keywords
    tokenize = 'porter unicode61'              -- stemming + unicode word-splitting
);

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
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approval_requests(status);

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
CREATE INDEX IF NOT EXISTS idx_operations_status ON operations(status);
CREATE INDEX IF NOT EXISTS idx_operations_thread ON operations(thread_id);

CREATE TABLE IF NOT EXISTS execution_attempts (
    attempt_id      TEXT PRIMARY KEY,          -- att-{uuid4hex}
    operation_id    TEXT NOT NULL,             -- FK-by-convention to operations
    attempt_no      INTEGER NOT NULL,          -- 1-based per operation
    thread_id       TEXT NOT NULL,             -- thread that ran this attempt (may
                                               --   differ from the first after restart)
    trace_id        TEXT,                      -- per-attempt trace id — the reason the
    request_id      TEXT,                      --   operation has its own identity (D14)
    mode            TEXT NOT NULL CHECK (mode IN ('auto','approved')),
    status          TEXT NOT NULL CHECK (status IN ('STARTED','SUCCEEDED','FAILED','UNKNOWN')),
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    duration_ms     INTEGER,
    result_json     TEXT,
    error           TEXT,
    roi_json        TEXT                       -- filled by finalize, latest attempt
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_op_no ON execution_attempts(operation_id, attempt_no);
CREATE INDEX IF NOT EXISTS idx_attempts_op ON execution_attempts(operation_id);
"""


async def open_store(path: str | Path) -> aiosqlite.Connection:
    """Open (creating parents + tables if absent) the state database in WAL mode.

    The caller owns the connection: exiting its context / closing it IS the
    shutdown (same lifecycle rule as the LangGraph saver — no close() dance).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(p))
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.executescript(_APP_DDL)
    await _migrate(conn)
    await conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Migrations (the module docstring's escape hatch — first real use).
# CREATE TABLE IF NOT EXISTS silently skips changed DDL, so a column added
# to _APP_DDL never reaches an EXISTING database; each migration is an
# explicit guarded ALTER keyed on PRAGMA user_version. Fresh databases get
# the column from the DDL and only the version bump runs.
# ---------------------------------------------------------------------------

# v1: approval_requests.incident_id (sentinel-ops-v3 D3 — the gate's
# pre-interrupt ingest push persists its id on the row; the resume replay
# reads it back, because an interrupted node's state update never lands).
_SCHEMA_VERSION = 1


async def _migrate(conn: aiosqlite.Connection) -> None:
    cur = await conn.execute("PRAGMA user_version")
    version = (await cur.fetchone())[0]
    if version >= _SCHEMA_VERSION:
        return
    if version < 1:
        # Column-presence check: fresh DBs already carry it via the DDL
        # (CREATE TABLE IF NOT EXISTS created it this run); existing DBs
        # skipped the changed DDL and need the explicit ALTER.
        cur = await conn.execute("PRAGMA table_info(approval_requests)")
        columns = {row[1] for row in await cur.fetchall()}
        if "incident_id" not in columns:
            await conn.execute(
                "ALTER TABLE approval_requests ADD COLUMN incident_id TEXT"
            )
    await conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


# ---------------------------------------------------------------------------
# Timestamp convention (design Data Storage — one format, one writer):
# every TEXT timestamp column stores UTC as YYYY-MM-DDTHH:MM:SS.mmmZ.
# Mixed formats are the classic source of expiry-comparison bugs;
# expires_at against now gets one writer, one parser, one format.
# ---------------------------------------------------------------------------


def utc_now_text() -> str:
    """The single writer for every TEXT timestamp column."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def parse_utc(text: str) -> datetime:
    """The single parser — returns an aware UTC datetime.

    Naive input (no offset) is NORMALIZED to UTC per the convention above,
    never rejected and never returned naive: comparing a naive stamp against
    an aware cutoff TypeErrors the whole call (v9 m5 — one naive timestamp
    from the wire killed the entire telemetry tool call). "Skip, never
    guess" governs ABSENT/unparsable stamps (callers skip those); a parsed
    naive stamp has the documented UTC interpretation, not a guess."""
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def utc_days_ago_text(days: int) -> str:
    """The retention-cutoff writer — same format as utc_now_text (one
    format, one parser): retention DELETEs compare the TEXT timestamp
    columns against it lexicographically, so a drifted format here would
    silently prune the wrong rows (Task 5.1, D9)."""
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
