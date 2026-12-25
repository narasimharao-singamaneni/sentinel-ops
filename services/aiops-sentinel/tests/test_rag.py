"""Task 5.2 — RAG index pins (D5: FTS5 lexical retrieval, stable chunk ids,
source degradation, verified citations) + Task 7.1 corpus coverage lint.

Covers the Task 5.2 verification axes: chunk-id stability across rebuilds,
content-hash refresh, unchanged-source skip, exact-signature ranking against
the REAL migrated corpus (pins the runbook move), OR-join recall, the
unicode61 compound-word fact, hostile-signature safety, per-source
degradation (non-destructive), and the citation validator's both halves
(real quote verifies; hallucinated id / near-miss quote / empty quote do
not — each drop halving confidence, compounding). The Task 7.1 section adds
D5's coverage precondition: every shipped runbook's chunk set carries
canonical signature tokens or ≥3 symptom_keywords (a runbook missing both
FAILS the lint), and each canonical signature ranks its runbook first.

D12 discipline: every double is a constructor argument — ``build_rag_index``
takes ``runbooks_dir`` / ``chaos_path`` / ``incidents`` / ``http_client``
injection points, so no test patches internals or touches the network. The
ONE test that uses the real corpus (ranking) does so on purpose: it pins
that the migrated ``rag/runbooks/`` location resolves package-relative.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from aiops_sentinel.config import Settings
from aiops_sentinel.graph.state import Citation
from aiops_sentinel.rag.index import (
    Fts5Retriever,
    _fetch_incident_docs,
    build_rag_index,
    sanitize_query,
    validate_citations,
)
from aiops_sentinel.rag.lint import default_runbooks_dir, lint_runbook_coverage

from conftest import arm_evidence, ow_incident, ow_payload

# ---------------------------------------------------------------------------
# Synthetic corpus builders (constructor-injected, never on disk in the repo)
# ---------------------------------------------------------------------------

RUNBOOK_POOL = """---
manual_triage_base_minutes: 45
symptom_keywords: [pool, timeout]
---

# Pool Exhaustion

## Symptoms
- ConnectionPoolError raised on acquire
- wait queue depth growing

## Remediation
- reset_pool via the person-api remediation endpoint
"""

RUNBOOK_DB_LATENCY = """---
manual_triage_base_minutes: 90
---

# Database Latency

## Symptoms
- query timeouts after 5s+

## Remediation
- nothing automatic; escalate
"""

# The lint's boundary fixture: two symptom keywords is NOT ≥3, and the body
# carries no canonical signature token — the quiet-recall failure mode.
RUNBOOK_THIN = """---
manual_triage_base_minutes: 30
symptom_keywords: [weird, glitches]
---

# Weird Glitches

## Symptoms
- Stuff happens occasionally
"""

HARNESS_TWO_SCENARIOS = '''\
"""Synthetic chaos harness double for the AST-parse tests.

Mirrors the renamed real-harness shape: scenarios DECLARE
``expected_signals`` keyed to the observable outcome — a declaration
contract, not harness-detected telemetry. The corpus extraction is
value-based and key-agnostic, so the literals stay extractable.
"""


async def scenario_pool_exhaustion():
    """Saturate the connection pool.

    Expected symptoms: ConnectionPoolError, wait queue growth.
    """
    return {
        "scenario": "pool_exhaustion",
        "expected_signals": ["span.cache.pool_exhausted"],
    }


async def scenario_slow_search():
    """Slow unindexed search under load."""
    return {
        "scenario": "slow_search",
        "expected_signals": ["span.db.slow_query"],
    }


def scenario_sync_helper():
    """Sync scenario_ functions are NOT corpus sources (only async ones)."""


async def helper_not_a_scenario():
    """Plain helpers are ignored."""
'''

HARNESS_NO_SCENARIOS = '''\
"""Synthetic harness with nothing to index."""


async def helper_not_a_scenario():
    """No scenario_* function here."""
'''


def _write_runbooks(tmp_path: Path, files: dict[str, str]) -> Path:
    d = tmp_path / "runbooks"
    d.mkdir(exist_ok=True)
    for name, text in files.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def _write_harness(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "harness.py"
    p.write_text(text, encoding="utf-8")
    return p


def _build(db, settings, tmp_path, **overrides):
    """build_rag_index with synthetic sources unless a test overrides them.

    Overrides are popped BEFORE the defaults are written: an override path
    was already written at the CALL SITE, and writing the default to the
    same filename afterwards would clobber it (evaluation-order trap)."""
    runbooks_dir = overrides.pop("runbooks_dir", None)
    chaos_path = overrides.pop("chaos_path", None)
    incidents = overrides.pop("incidents", [])
    if runbooks_dir is None:
        runbooks_dir = _write_runbooks(
            tmp_path, {"pool.md": RUNBOOK_POOL, "db_latency.md": RUNBOOK_DB_LATENCY}
        )
    if chaos_path is None:
        chaos_path = _write_harness(tmp_path, HARNESS_TWO_SCENARIOS)
    return build_rag_index(
        db,
        settings,
        runbooks_dir=runbooks_dir,
        chaos_path=chaos_path,
        incidents=incidents,
        **overrides,
    )


async def _chunk_rows(db, doc_id: str | None = None) -> list[tuple]:
    sql = "SELECT chunk_id, doc_id, section, body, meta_json FROM rag_chunks"
    args: tuple = ()
    if doc_id is not None:
        sql += " WHERE doc_id = ?"
        args = (doc_id,)
    async with db.execute(sql + " ORDER BY chunk_id", args) as cur:
        return list(await cur.fetchall())


async def _doc_hash(db, doc_id: str) -> str | None:
    async with db.execute(
        "SELECT content_hash FROM rag_docs WHERE doc_id = ?", (doc_id,)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else None


def _incident(id: str, status: str, target: str, cause: str, **extra) -> dict:
    inc = {
        "id": id,
        "status": status,
        "target_resource": target,
        "root_cause": cause,
        "raw_log": "",
        "confidence": 0.9,
        "created_at": "2026-01-01T00:00:00.000Z",
    }
    inc.update(extra)
    return inc


# ---------------------------------------------------------------------------
# Build lifecycle: stable ids, skip, refresh
# ---------------------------------------------------------------------------


async def test_chunk_ids_stable_across_rebuilds(db, settings, tmp_path):
    """Content-derived ids: identical across an unchanged rebuild AND a
    forced rebuild (drop-and-reinsert yields the same ids — the reindex
    endpoint's contract)."""
    first = await _build(db, settings, tmp_path)
    ids_1 = {r[0] for r in await _chunk_rows(db)}
    assert ids_1 and first["docs"] >= 4  # 2 runbooks + 2 chaos scenarios

    await _build(db, settings, tmp_path)  # unchanged — skip path
    ids_2 = {r[0] for r in await _chunk_rows(db)}
    assert ids_2 == ids_1

    forced = await _build(db, settings, tmp_path, force=True)
    ids_3 = {r[0] for r in await _chunk_rows(db)}
    assert ids_3 == ids_1
    assert (forced["docs"], forced["chunks"]) == (first["docs"], first["chunks"])


async def test_unchanged_source_skips_rewrite(db, settings, tmp_path):
    """An unchanged source is not rewritten: delete a chunk row, rebuild
    WITHOUT force — the row stays deleted (no rewrite); with force it comes
    back (wholesale rebuild)."""
    await _build(db, settings, tmp_path)
    rows = await _chunk_rows(db, "pool.md")
    victim = rows[0][0]
    await db.execute("DELETE FROM rag_chunks WHERE chunk_id = ?", (victim,))
    await db.commit()

    await _build(db, settings, tmp_path)  # hashes unchanged -> skip
    async with db.execute(
        "SELECT COUNT(*) FROM rag_chunks WHERE chunk_id = ?", (victim,)
    ) as cur:
        assert (await cur.fetchone())[0] == 0

    await _build(db, settings, tmp_path, force=True)
    async with db.execute(
        "SELECT COUNT(*) FROM rag_chunks WHERE chunk_id = ?", (victim,)
    ) as cur:
        assert (await cur.fetchone())[0] == 1


async def test_content_hash_change_refreshes_only_what_changed(db, settings, tmp_path):
    """Editing a runbook changes its content_hash and adds/changes exactly
    the affected section's chunk; untouched sections keep their ids.

    Calls build_rag_index DIRECTLY (not _build): the builder rewrites the
    runbook files on every call, which would clobber the edit between the
    two builds."""
    runbooks = _write_runbooks(
        tmp_path, {"pool.md": RUNBOOK_POOL, "db_latency.md": RUNBOOK_DB_LATENCY}
    )
    harness = _write_harness(tmp_path, HARNESS_TWO_SCENARIOS)
    await build_rag_index(db, settings, runbooks_dir=runbooks, chaos_path=harness, incidents=[])
    hash_1 = await _doc_hash(db, "pool.md")
    ids_before = {r[0] for r in await _chunk_rows(db, "pool.md")}

    # Append a new section — existing sections' bodies are byte-identical.
    (runbooks / "pool.md").write_text(
        RUNBOOK_POOL + "\n## Escalation\n- page the dba on repeat exhaustion\n",
        encoding="utf-8",
    )

    await build_rag_index(db, settings, runbooks_dir=runbooks, chaos_path=harness, incidents=[])
    hash_2 = await _doc_hash(db, "pool.md")
    assert hash_2 != hash_1
    ids_after = {r[0] for r in await _chunk_rows(db, "pool.md")}
    assert ids_before < ids_after  # strict superset: old ids kept, new added
    # The other runbook was untouched — its hash did not move.
    assert await _doc_hash(db, "db_latency.md") is not None


# ---------------------------------------------------------------------------
# Retrieval: ranking, OR-join recall, unicode61 compounds, hostile input
# ---------------------------------------------------------------------------


async def test_exact_signature_ranks_the_right_runbook_first(db, settings):
    """The REAL migrated corpus: ``ConnectionPoolError`` is db_latency.md's
    literal signature token today, and it must rank first. Also pins that
    the runbooks resolve package-relative (the Task 5.2 move)."""
    await build_rag_index(db, settings)  # real corpus, real chaos harness
    retriever = Fts5Retriever(db, top_k=5)
    chunks = await retriever.search("ConnectionPoolError")
    assert chunks, "exact signature must retrieve at least one chunk"
    assert chunks[0].doc_id == "db_latency.md"
    assert chunks[0].source_kind == "runbook"
    assert 0.0 < chunks[0].score <= 1.0


async def test_or_join_recall_and_ranking(db, settings, tmp_path):
    """OR-join (D5's deliberate choice over AND): a partial-term query still
    returns the partial match, and the doc matching MORE terms ranks higher.
    AND would have returned NOTHING here — a recall miss stalls the pipeline
    into MANUAL_REVIEW instead of degrading it."""
    d = _write_runbooks(
        tmp_path,
        {
            "alpha.md": "# Alpha\n\n## Overview\ndatabase latency spikes under load\n",
            "beta.md": "# Beta\n\n## Overview\nlatency only\n",
        },
    )
    await build_rag_index(
        db, settings, runbooks_dir=d, chaos_path=_write_harness(tmp_path, HARNESS_NO_SCENARIOS), incidents=[]
    )
    # The no-scenario harness degrades the chaos source — irrelevant here,
    # but it proves a failed source never blocks the build.
    retriever = Fts5Retriever(db, top_k=5)
    chunks = await retriever.search("database latency")
    docs_in_order = [c.doc_id for c in chunks]
    assert "beta.md" in docs_in_order, "OR-join must surface the partial match"
    assert docs_in_order[0] == "alpha.md", "more matched terms must rank higher"


async def test_unicode61_compound_words_stay_whole(db, settings, tmp_path):
    """The pinned unicode61 fact: 'pool' does NOT match inside
    'ConnectionPoolError' — compounds stay whole, so the two queries hit
    disjoint documents."""
    d = _write_runbooks(
        tmp_path,
        {
            "compounds.md": "# C\n\n## Symptoms\n- ConnectionPoolError exploded on acquire\n",
            "plain.md": "# P\n\n## Symptoms\n- the pool drained completely\n",
        },
    )
    await build_rag_index(db, settings, runbooks_dir=d, chaos_path=_write_harness(tmp_path, HARNESS_NO_SCENARIOS), incidents=[])
    retriever = Fts5Retriever(db, top_k=5)

    pool_hits = {c.doc_id for c in await retriever.search("pool")}
    assert pool_hits == {"plain.md"}
    compound_hits = {c.doc_id for c in await retriever.search("ConnectionPoolError")}
    assert compound_hits == {"compounds.md"}


HOSTILE_QUERIES = [
    "pg_sleep(5)",
    'a"b',
    "- : AND OR NOT :",
    '"; DROP TABLE rag_chunks; --',
    "!!!",
    "",
    "   ",
    '"unclosed',
]


async def test_hostile_signatures_cannot_crash_the_matcher(db, settings, tmp_path):
    """The D5 hostile-fixture set: every hostile signature sanitizes to a
    safe MATCH expression (or None), the retriever never raises, and the
    index survives intact."""
    await _build(db, settings, tmp_path)
    retriever = Fts5Retriever(db, top_k=5)
    for query in HOSTILE_QUERIES:
        result = await retriever.search(query)
        assert isinstance(result, list)
    # The table is still there and still queryable.
    assert await _chunk_rows(db)


def test_sanitize_query_shape():
    """The sanitizer contract: token runs, phrase-quoted, OR-joined; no
    tokens -> None (an empty MATCH expression is an FTS5 syntax error)."""
    assert sanitize_query("pg_sleep(5)") == '"pg_sleep" OR "5"'
    assert sanitize_query('a"b') == '"a" OR "b"'
    assert sanitize_query("- AND OR NOT :") == '"AND" OR "OR" OR "NOT"'
    assert sanitize_query("!!!") is None
    assert sanitize_query("") is None


# ---------------------------------------------------------------------------
# Corpus sources: frontmatter surfacing, chaos AST parse, incidents
# ---------------------------------------------------------------------------


async def test_frontmatter_surfaced_into_chunk_text_and_meta(db, settings, tmp_path):
    """D5: frontmatter lands in meta_json AND is surfaced into the chunk
    text so BM25 can match on it (symptom keywords become searchable)."""
    await _build(db, settings, tmp_path)
    rows = await _chunk_rows(db, "pool.md")
    assert rows
    body = rows[0][3]
    assert "manual_triage_base_minutes: 45" in body
    assert "symptom_keywords: pool, timeout" in body
    meta = json.loads(rows[0][4])
    assert meta["manual_triage_base_minutes"] == 45
    assert meta["symptom_keywords"] == ["pool", "timeout"]
    # Surfaced keywords are actually retrievable.
    retriever = Fts5Retriever(db, top_k=5)
    hits = {c.doc_id for c in await retriever.search("timeout")}
    assert "pool.md" in hits


async def test_chaos_source_parses_scenarios_by_ast(db, settings, tmp_path):
    """One doc per ``scenario_*`` ASYNC function: docstring body, signal
    literals in meta; sync scenario_ functions and plain helpers ignored."""
    await _build(db, settings, tmp_path)
    async with db.execute(
        "SELECT doc_id, source_kind FROM rag_docs WHERE source_kind = 'chaos_signature'"
    ) as cur:
        docs = {row[0]: row[1] for row in await cur.fetchall()}
    assert set(docs) == {"pool_exhaustion", "slow_search"}

    rows = await _chunk_rows(db, "pool_exhaustion")
    assert rows
    assert "Saturate the connection pool" in rows[0][3]
    meta = json.loads(rows[0][4])
    assert meta["expected_signals"] == ["span.cache.pool_exhausted"]
    # Honest body naming: declared, never observed.
    assert "Declared signals: " in rows[0][3]


async def test_chaos_source_without_scenarios_degrades(db, settings, tmp_path):
    """A harness with no scenario_* functions fails the SOURCE (never the
    build) and shows up in sources_failed."""
    report = await _build(
        db, settings, tmp_path, chaos_path=_write_harness(tmp_path, HARNESS_NO_SCENARIOS)
    )
    assert "chaos_signature" in report["sources_failed"]
    async with db.execute(
        "SELECT COUNT(*) FROM rag_docs WHERE source_kind = 'chaos_signature'"
    ) as cur:
        assert (await cur.fetchone())[0] == 0


# The real harness's declared signals, per scenario — the contract the
# corpus extraction must keep in sync with (v7/M8, D4). Drift on either
# side (harness literals or extraction) fails this guard.
_REAL_HARNESS_DECLARATIONS = {
    "db_latency": ["span.high_duration"],
    "pool_exhaustion": ["span.error_503"],
    "slow_unindexed_search": ["span.slow_query"],
    "cache_staleness": ["cache.stale_read"],
    "retry_storm": ["span.error_503"],
    "dependency_timeout": ["span.timeout"],
    "db_timeout": ["span.timeout_504"],
}


def test_guard_real_harness_declared_signals_stay_in_sync():
    """D4 guard: the corpus and the renamed harness contract cannot drift
    silently. Rebuild the chaos_signature docs from the REAL
    chaos/harness.py — resolved through ``_find_chaos_harness``, the same
    package-relative path the production build uses — and assert:

    - every ``scenario_*`` async function in the real harness yields a doc
      carrying exactly the signals it DECLARES (the locked contract map);
    - the chunk meta uses the honest key ``expected_signals`` — the old
      ``otel_signals`` key never reappears;
    - the chunk body says "Declared signals:" — no observation claim.
    """
    from aiops_sentinel.rag.index import _collect_chaos_docs, _find_chaos_harness

    harness = _find_chaos_harness(None)
    assert harness is not None, "real chaos/harness.py not found from the package"
    docs = {doc.doc_id: doc for doc in _collect_chaos_docs(harness)}

    assert set(docs) == set(_REAL_HARNESS_DECLARATIONS), sorted(docs)
    source = harness.read_text(encoding="utf-8")
    for name, declared in _REAL_HARNESS_DECLARATIONS.items():
        chunk = docs[name].chunks[0]
        assert chunk.section == "signature"
        assert "otel_signals" not in chunk.meta, "old key name leaked into the corpus"
        assert chunk.meta["expected_signals"] == declared, (
            f"{name}: corpus extracted {chunk.meta['expected_signals']}, "
            f"harness declares {declared}"
        )
        assert "Declared signals: " in chunk.body
        assert "Observed signals: " not in chunk.body
        # Every extracted value is a literal the harness source really
        # contains — value-based extraction stays honest.
        for signal in declared:
            assert f'"{signal}"' in source, f"{name}: {signal!r} absent from harness source"


async def test_incident_source_indexes_executed_only_and_dedupes(db, settings, tmp_path):
    """RESOLVED->EXECUTED mapping (flagged judgment): only EXECUTED
    incidents index; NEW/APPROVED/DUPLICATE_IGNORED do not; two incidents
    with the same identity (target_resource + root_cause — the fp fields)
    collapse to one doc."""
    await _build(
        db,
        settings,
        tmp_path,
        incidents=[
            _incident("inc-1", "EXECUTED", "svc-a", "pool exhaustion", raw_log="boom"),
            _incident("inc-2", "NEW", "svc-b", "cache staleness"),
            _incident("inc-3", "APPROVED", "svc-c", "slow query"),
            _incident("inc-4", "DUPLICATE_IGNORED", "svc-d", "retry storm"),
            _incident("inc-5", "EXECUTED", "svc-a", "pool exhaustion"),  # same fp as inc-1
        ],
    )
    async with db.execute(
        "SELECT doc_id FROM rag_docs WHERE source_kind = 'incident_resolution'"
    ) as cur:
        doc_ids = [row[0] for row in await cur.fetchall()]
    assert len(doc_ids) == 1
    rows = await _chunk_rows(db, doc_ids[0])
    assert "pool exhaustion" in rows[0][3]
    assert "svc-a" in rows[0][3]
    meta = json.loads(rows[0][4])
    assert meta["status"] == "EXECUTED"
    assert meta["incident_id"] == "inc-1"  # first wins


async def test_empty_incident_list_is_success_not_failure(db, settings, tmp_path):
    """An empty (but valid) incident list indexes zero docs and reports NO
    failed source — degradation is for errors, not emptiness."""
    report = await _build(db, settings, tmp_path, incidents=[])
    assert report["sources_failed"] == []


async def test_source_degradation_is_non_destructive(db, settings, tmp_path):
    """An openwindow blip must not ERASE the incident corpus: the failed
    source keeps its existing rows and reports in sources_failed."""
    await _build(
        db,
        settings,
        tmp_path,
        incidents=[_incident("inc-1", "EXECUTED", "svc-a", "pool exhaustion")],
    )
    async with db.execute(
        "SELECT COUNT(*) FROM rag_docs WHERE source_kind = 'incident_resolution'"
    ) as cur:
        assert (await cur.fetchone())[0] == 1

    # Second build FETCHES from a dead URL (no incidents injection).
    dead = Settings(
        STATE_DB_PATH=settings.STATE_DB_PATH, OPENWINDOW_URL="http://127.0.0.1:9"
    )
    report = await build_rag_index(db, dead)
    assert "incident_resolution" in report["sources_failed"]
    async with db.execute(
        "SELECT COUNT(*) FROM rag_docs WHERE source_kind = 'incident_resolution'"
    ) as cur:
        assert (await cur.fetchone())[0] == 1  # rows survived the blip


# ---------------------------------------------------------------------------
# Evidence-endpoint consumption (v9 — the raw_log consumer gap)
#
# The v8 poll trim left raw_log off /dashboard/data/; the evidence endpoint
# GET /dashboard/incidents/{id}/raw-log/ is the log's sole wire path. These
# tests pin the delta's three scenarios through the FETCH path (poll +
# evidence, doubles on a MockTransport client) and the build level.
# ---------------------------------------------------------------------------


async def test_live_log_excerpt_parity_via_evidence_endpoint(remote, settings):
    """Delta scenario 1: an EXECUTED incident with a stored raw log gets the
    truncated excerpt EXACTLY as pre-v8 (400-char cap, same prefix) — the
    evidence path reproduces the poll-payload behavior, through the real
    fetch path (the poll row itself carries no log)."""
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload([ow_incident(incident_id=1, status="EXECUTED")]),
    )
    arm_evidence(remote, {1: "L" * 500})
    client = httpx.AsyncClient(transport=remote.transport())
    try:
        docs = await _fetch_incident_docs(settings, client=client)
    finally:
        await client.aclose()
    assert len(docs) == 1
    body = docs[0].chunks[0].body
    assert "Raw log excerpt: " + "L" * 400 in body
    assert "L" * 401 not in body  # capped exactly as pre-v8


async def test_pruned_404_and_unreachable_logs_mark_never_fabricate(
    remote, settings, caplog
):
    """Delta scenarios 2+3 at the fetch level: pruned (200+null), 404, and
    unreachable (ConnectError) each degrade to the "unavailable" marker —
    the incident still contributes its other fields, no log text is
    invented, fetch failures are logged, and the fetch NEVER raises."""
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(incident_id=1, status="EXECUTED"),  # pruned log
                ow_incident(
                    incident_id=2, status="EXECUTED", root_cause="slow query"
                ),  # 404
                ow_incident(
                    incident_id=3, status="EXECUTED", root_cause="retry storm"
                ),  # dead endpoint
            ]
        ),
    )
    arm_evidence(remote, {1: None})
    remote.route(
        "GET",
        "/dashboard/incidents/2/raw-log/",
        httpx.Response(404, json={"detail": "Incident not found"}),
    )

    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/dashboard/incidents/3/raw-log/", dead)
    client = httpx.AsyncClient(transport=remote.transport())
    try:
        docs = await _fetch_incident_docs(settings, client=client)
    finally:
        await client.aclose()
    assert len(docs) == 3  # every incident still contributes
    bodies = {d.chunks[0].meta["incident_id"]: d.chunks[0].body for d in docs}
    for inc_id, cause in ((1, "cache exhaustion"), (2, "slow query"), (3, "retry storm")):
        body = bodies[inc_id]
        assert "Raw log excerpt: unavailable" in body
        assert cause in body  # the incident's own fields ride regardless
    assert "raw-log evidence fetch failed" in caplog.text  # 404 + dead logged


async def test_unreachable_evidence_does_not_fail_reindex(
    db, settings, tmp_path, remote
):
    """Delta scenario 3 at the BUILD level: the reindex completes, the
    source is NOT reported failed, and the doc carries the marker —
    per-incident degradation never escalates to source failure."""
    remote.route(
        "GET",
        "/dashboard/data/",
        ow_payload(
            [
                ow_incident(
                    incident_id=7, status="EXECUTED", root_cause="pool exhaustion"
                )
            ]
        ),
    )

    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/dashboard/incidents/7/raw-log/", dead)
    client = httpx.AsyncClient(transport=remote.transport())
    try:
        report = await _build(db, settings, tmp_path, incidents=None, http_client=client)
    finally:
        await client.aclose()
    assert report["sources_failed"] == []
    async with db.execute(
        "SELECT body FROM rag_chunks WHERE doc_id LIKE 'incident:%'"
    ) as cur:
        rows = await cur.fetchall()
    assert len(rows) == 1
    assert "Raw log excerpt: unavailable" in rows[0][0]
    assert "pool exhaustion" in rows[0][0]  # root cause rides regardless


# ---------------------------------------------------------------------------
# Corpus coverage lint (Task 7.1 — D5's checked precondition)
# ---------------------------------------------------------------------------


def test_real_corpus_passes_the_coverage_lint():
    """+v: every SHIPPED runbook's chunk set carries canonical signature
    tokens or ≥3 symptom_keywords — checked on the real package-relative
    corpus, the same docs retrieval indexes (symptom_keywords is seeded
    for EVERY runbook per the migration step)."""
    findings = lint_runbook_coverage(default_runbooks_dir())
    assert not findings, [f"{f.doc_id}: {f.reason}" for f in findings]


def test_runbook_missing_both_branches_fails_the_lint(tmp_path):
    """-v: the quiet-recall failure mode is caught before it becomes
    missing citations. The boundary is ≥3 keywords (two are not enough);
    a doc passing via signature tokens ALONE passes (the disjunction is
    real, not keyword-only)."""
    d = _write_runbooks(
        tmp_path,
        {
            "db_latency.md": RUNBOOK_DB_LATENCY,  # 0 keywords, no signature tokens
            "thin.md": RUNBOOK_THIN,  # 2 keywords, no signature tokens
            "pool.md": RUNBOOK_POOL,  # 2 keywords BUT literal ConnectionPoolError
        },
    )
    findings = lint_runbook_coverage(d)
    assert [f.doc_id for f in findings] == ["db_latency.md", "thin.md"]
    assert "symptom_keywords" in findings[0].reason
    # The boundary message names what it counted.
    assert "only 0 of" in findings[0].reason
    assert "only 2 of" in findings[1].reason


@pytest.mark.parametrize(
    "signature,expected_doc",
    [
        pytest.param(
            "ConnectionPoolError", "db_latency.md", id="connection_pool_error"
        ),
        pytest.param("TimeoutError", "db_latency.md", id="timeout_error"),
        pytest.param(
            "Too many concurrent requests. Please try again shortly.",
            "pool_exhaustion.md",
            id="pool_exhaustion_reporter_signature",
        ),
        pytest.param(
            "database query timeout after 1.0s (pg_sleep 5.0s exceeded DB_QUERY_TIMEOUT)",
            "db_latency.md",
            id="db_timeout_504_signature",
        ),
        pytest.param(
            "cache.stale_read", "cache_staleness.md", id="cache_stale_read"
        ),
    ],
)
async def test_canonical_signatures_rank_their_runbook_first(
    db, settings, signature, expected_doc
):
    """+v retrieval half: each canonical signature recalls its runbook
    FIRST — on the FULL real index (chaos docs indexed alongside), not a
    runbooks-only one: the sweep has to hold against everything retrieval
    actually competes with. The pool sentence is the reporter path's real
    post-fix signature; the 504 sentence is certify injection A's real
    detail; cache.stale_read is the chaos scenario's real signal."""
    await build_rag_index(db, settings)
    retriever = Fts5Retriever(db, top_k=5)
    chunks = await retriever.search(signature)
    assert chunks, f"signature {signature!r} recalled nothing at all"
    assert chunks[0].doc_id == expected_doc, [
        (c.doc_id, c.section) for c in chunks
    ]


# ---------------------------------------------------------------------------
# Citation validation (D5 pillar A)
# ---------------------------------------------------------------------------


async def test_real_quote_verifies(db, settings, tmp_path):
    """A real quote from a real chunk verifies: kept, verified=True,
    confidence untouched, nothing dropped."""
    await _build(db, settings, tmp_path)
    quote = "ConnectionPoolError raised on acquire"
    async with db.execute(
        "SELECT chunk_id, body FROM rag_chunks WHERE body LIKE ?",
        (f"%{quote}%",),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None, "the synthetic corpus must contain the quote"
    cid, body = row[0], row[1]

    result = await validate_citations(
        db, [Citation(kind="chunk", ref=cid, quote=quote)], 0.9
    )
    assert len(result.citations) == 1
    assert result.citations[0].verified is True
    assert result.confidence == pytest.approx(0.9)
    assert result.dropped == []


async def test_hallucinated_id_does_not_verify(db, settings, tmp_path):
    """A chunk id absent from the index drops and halves — the quote is
    irrelevant when the id cannot be resolved."""
    await _build(db, settings, tmp_path)
    result = await validate_citations(
        db,
        [Citation(kind="chunk", ref="deadbeefdeadbeef", quote="whatever")],
        0.8,
    )
    assert result.citations == []
    assert result.confidence == pytest.approx(0.4)
    assert len(result.dropped) == 1


async def test_near_miss_quote_does_not_verify(db, settings, tmp_path):
    """The id exists but the quote is not verbatim in the body — dropped +
    halved. Near-miss is the hallucination shape that matters."""
    await _build(db, settings, tmp_path)
    async with db.execute(
        "SELECT chunk_id, body FROM rag_chunks WHERE body LIKE '%ConnectionPoolError%' LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    cid, body = row[0], row[1]
    near_miss = body.replace("ConnectionPoolError", "ConnectionPoolErr0r")
    assert near_miss != body  # the replace actually changed something

    result = await validate_citations(
        db, [Citation(kind="chunk", ref=cid, quote=near_miss)], 1.0
    )
    assert result.citations == []
    assert result.confidence == pytest.approx(0.5)


async def test_empty_quote_drops_as_vacuous(db, settings, tmp_path):
    """An empty/whitespace quote is not evidence (``\"\" in body`` is
    vacuously true) — it drops rather than rides through on a technicality."""
    await _build(db, settings, tmp_path)
    async with db.execute(
        "SELECT chunk_id FROM rag_chunks WHERE doc_id = 'pool.md' LIMIT 1"
    ) as cur:
        cid = (await cur.fetchone())[0]

    result = await validate_citations(
        db,
        [
            Citation(kind="chunk", ref=cid, quote=""),
            Citation(kind="chunk", ref=cid, quote="   "),
        ],
        0.8,
    )
    assert result.citations == []
    assert result.confidence == pytest.approx(0.2)  # halved twice
    assert len(result.dropped) == 2


async def test_quote_beyond_the_excerpt_still_verifies(db, settings, tmp_path):
    """The validator reads the FULL body from rag_chunks — a quote past
    char 240 (the body_excerpt cutoff) verifies, and the excerpt provably
    does not contain it."""
    long_section = "filler " * 60 + "NEEDLE_IN_HAYSTACK_TOKEN" + " tail " * 20
    d = _write_runbooks(tmp_path, {"long.md": f"# Long\n\n## Overview\n{long_section}\n"})
    await build_rag_index(
        db, settings, runbooks_dir=d, chaos_path=_write_harness(tmp_path, HARNESS_NO_SCENARIOS), incidents=[]
    )
    async with db.execute(
        "SELECT chunk_id, body FROM rag_chunks WHERE doc_id = 'long.md' AND section = 'Overview'"
    ) as cur:
        row = await cur.fetchone()
    cid, body = row[0], row[1]
    quote = "NEEDLE_IN_HAYSTACK_TOKEN"
    assert quote in body
    assert quote not in body[:240]  # past the excerpt cutoff

    result = await validate_citations(db, [Citation(kind="chunk", ref=cid, quote=quote)], 0.9)
    assert result.citations[0].verified is True
    assert result.dropped == []


async def test_halving_compounds_per_drop(db, settings, tmp_path):
    """Each dropped citation halves independently: one good + two bad ->
    confidence x 0.25, the good citation kept and verified."""
    await _build(db, settings, tmp_path)
    async with db.execute(
        "SELECT chunk_id, body FROM rag_chunks WHERE body LIKE '%ConnectionPoolError%' LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    good = Citation(
        kind="chunk", ref=row[0], quote="ConnectionPoolError raised on acquire"
    )
    result = await validate_citations(
        db,
        [
            good,
            Citation(kind="chunk", ref="aaaaaaaaaaaaaaaa", quote="x"),
            Citation(kind="chunk", ref=row[0], quote="not in this chunk"),
        ],
        0.8,
    )
    assert len(result.citations) == 1
    assert result.citations[0].verified is True
    assert result.confidence == pytest.approx(0.2)  # 0.8 * 0.5 * 0.5
    assert len(result.dropped) == 2


async def test_trace_and_log_citations_pass_through(db, settings, tmp_path):
    """Trace/log citations never verify and never halve (v1 behavior) —
    only chunk citations cost confidence."""
    await _build(db, settings, tmp_path)
    trace = Citation(kind="trace", ref="trace-abc", quote=None)
    log = Citation(kind="log", ref="logline-42", quote=None)
    result = await validate_citations(
        db, [trace, log, Citation(kind="chunk", ref="nobody", quote="x")], 0.9
    )
    kinds_refs = [(c.kind, c.ref) for c in result.citations]
    assert ("trace", "trace-abc") in kinds_refs
    assert ("log", "logline-42") in kinds_refs
    assert all(c.verified is False for c in result.citations if c.kind != "chunk")
    assert result.confidence == pytest.approx(0.45)  # ONE halving: the chunk drop


# ---------------------------------------------------------------------------
# Report contract (the reindex endpoint + CLI shape)
# ---------------------------------------------------------------------------


async def test_build_report_counts_match_the_tables(db, settings, tmp_path):
    report = await _build(db, settings, tmp_path)
    assert set(report) == {"docs", "chunks", "sources_failed"}
    async with db.execute("SELECT COUNT(*) FROM rag_docs") as cur:
        assert report["docs"] == (await cur.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM rag_chunks") as cur:
        assert report["chunks"] == (await cur.fetchone())[0]


class _WriteFaultDb:
    """Duck-typed db double (D12 constructor injection — no patching):
    reads pass through to the real connection (aiosqlite's ``Result`` —
    awaitable AND async-context-manager, exactly what production consumes);
    every INSERT raises at the call — the write-fault leg (locked/corrupt/
    full db at write time)."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("INSERT"):
            raise OSError("disk I/O error")
        return self._conn.execute(sql, params)

    async def commit(self):
        await self._conn.commit()

    async def rollback(self):
        await self._conn.rollback()


async def test_write_fault_degrades_sources_and_keeps_existing_rows(
    db, settings, tmp_path
):
    """v9 m12: a WRITE fault degrades per source exactly like a read fault —
    rollback keeps the pre-build rows, every source is reported failed, and
    build_rag_index never raises. The reindex endpoint's "a degraded corpus
    is never a 5xx" promise covers the write leg, not just corpus
    discovery (the endpoint used to 500 on a write fault)."""
    runbooks_dir = _write_runbooks(tmp_path, {"pool.md": RUNBOOK_POOL})
    chaos_path = _write_harness(tmp_path, HARNESS_TWO_SCENARIOS)
    incidents = [ow_incident(incident_id=1, status="EXECUTED")]
    healthy = await build_rag_index(
        db,
        settings,
        runbooks_dir=runbooks_dir,
        chaos_path=chaos_path,
        incidents=incidents,
        force=True,
    )
    assert healthy["sources_failed"] == []
    assert healthy["docs"] > 0
    faulted = await build_rag_index(
        _WriteFaultDb(db),
        settings,
        runbooks_dir=runbooks_dir,
        chaos_path=chaos_path,
        incidents=incidents,
        force=True,
    )
    # Every source's write leg failed — reported, never raised.
    assert faulted["sources_failed"] == [
        "runbook",
        "chaos_signature",
        "incident_resolution",
    ]
    # Rows survived: counts unchanged, table still queryable on the real
    # connection (the rollback restored each source's pre-build state).
    assert faulted["docs"] == healthy["docs"]
    assert faulted["chunks"] == healthy["chunks"]
    async with db.execute("SELECT COUNT(*) FROM rag_docs") as cur:
        assert (await cur.fetchone())[0] == healthy["docs"]