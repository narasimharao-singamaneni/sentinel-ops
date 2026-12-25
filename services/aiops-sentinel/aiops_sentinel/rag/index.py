"""Runbook RAG index (D5, Task 5.2) — FTS5 lexical retrieval, stable chunk
ids, source-degraded builds, and the verified-citation validator.

Corpus sources (design D5): runbooks (``rag/runbooks/*.md``, migrated from
the v1 service-root ``runbooks/`` — move, not duplicate), chaos/failure
signatures generated from ``chaos/`` scenario definitions (AST-parsed from
the harness — name, injected fault, expected symptoms; no import of the
chaos package), and historical resolutions from openwindow's
``/dashboard/data/`` poll plus the per-incident raw-log evidence endpoint
(v9 — the v8 poll trim left ``raw_log`` off the poll wire).

Status-vocabulary judgment (flagged): the design says "openwindow incidents
with status RESOLVED", but openwindow's FROZEN status vocabulary is
NEW/APPROVED/EXECUTED/DUPLICATE_IGNORED — there is no RESOLVED. EXECUTED
(remediation executed) is the closest terminal "resolved" state and is what
this source indexes; DUPLICATE_IGNORED is a dismissal, not a resolution.

Build policy: best-effort PER SOURCE — a failed source degrades to "nothing
new" with a warning and NEVER blocks startup. Degradation is also
non-destructive: a failed source keeps its existing indexed rows (an
openwindow blip must not erase the incident corpus). Within a source, a
rebuild is wholesale drop-and-reinsert when any content_hash changed (the
corpus is small; incremental diffing would be more code for no gain); an
unchanged source skips its rewrite entirely. ``force=True`` (the reindex
endpoint + CLI) always rebuilds — chunk ids are content-derived, so a
forced rebuild with unchanged content yields identical ids.

Citation validation (D5's pillar A, made verifiable): a chunk citation
verifies iff its ``chunk_id`` exists in the index AND its quote appears
verbatim in the chunk's FULL body — the lookup reads ``rag_chunks.body``
directly, because ``RetrievedChunk.body_excerpt`` carries only the first
240 chars and is far too short to be the verification surface. Each failed
citation is dropped AND halves the confidence (logged); trace/log citations
pass through unchanged (v1 behavior — they never verify, never halve). The
"only runbook citations failed" downgrade to MANUAL_REVIEW is enforced in
``diagnose_rca`` (Task 5.3), NOT here — this validator reports, the graph
decides.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import aiosqlite
import httpx

from ..config import Settings
from ..graph.state import Citation, RetrievedChunk
from ..store.db import utc_now_text
from ..tools.handlers import (  # single derivations — the RAG doc ids and
    _fetch_raw_log,  # the tool-side IncidentFp.fp can never drift apart;
    _incident_fp,  # and the evidence fetch shares ONE degradation policy.
)

log = logging.getLogger("aiops_sentinel.rag")

SourceKind = Literal["runbook", "chaos_signature", "incident_resolution"]

# ---------------------------------------------------------------------------
# Chunking primitives
# ---------------------------------------------------------------------------


def chunk_id_for(doc_id: str, section: str, body: str) -> str:
    """The design's stable id: ``sha256(doc_id + section + body)[:16]`` —
    literal concatenation, deterministic across rebuilds."""
    return hashlib.sha256((doc_id + section + body).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Chunk:
    """One indexed markdown section. ``body`` is the RANKED text (what FTS5
    sees); ``meta`` lands in the UNINDEXED ``meta_json`` column."""

    section: str
    body: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Doc:
    doc_id: str
    source_kind: SourceKind
    content_hash: str  # sha256 of the source — the staleness check
    chunks: list[Chunk]


def _coerce_meta_value(value: str) -> Any:
    """Frontmatter values: ``[a, b]`` lists, ints, floats, else strings.
    (No YAML dep — the frontmatter is ``key: value`` lines only; step 7's
    ``symptom_keywords`` seeding rides the list syntax.)"""
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [part.strip() for part in inner.split(",")] if inner else []
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    return value


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """``---``-delimited frontmatter → (meta, body). Unterminated blocks are
    treated as plain body (a malformed frontmatter degrades, never crashes
    the build)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            meta: dict[str, Any] = {}
            for line in lines[1:i]:
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key, value = key.strip(), value.strip()
                if key:
                    meta[key] = _coerce_meta_value(value)
            return meta, "\n".join(lines[i + 1:])
    return {}, text


_HEADING_RE = re.compile(r"^(#{2,3})[ \t]+(.*?)[ \t]*$")


def _split_sections(body: str) -> list[tuple[str, str]]:
    """Markdown ``##``/``###`` sections → [(section, raw_text)] where raw_text
    includes its heading line (verbatim-ness matters for citation quotes).
    The H1 preamble before the first ``##``/``###`` becomes a "(preamble)"
    chunk — the doc title is searchable text BM25 should see. ``####`` and
    deeper stay inside their parent section."""
    sections: list[tuple[str, str]] = []
    preamble: list[str] = []
    current: tuple[str, list[str]] | None = None
    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if current is not None:
                sections.append((current[0], "\n".join(current[1]).strip()))
            current = (m.group(2).strip(), [line])
        elif current is not None:
            current[1].append(line)
        else:
            preamble.append(line)
    if current is not None:
        sections.append((current[0], "\n".join(current[1]).strip()))
    pre = "\n".join(preamble).strip()
    if pre:
        sections.insert(0, ("(preamble)", pre))
    return sections


def _frontmatter_prefix(meta: dict[str, Any]) -> str:
    """Frontmatter surfaced INTO the chunk text (D5: "so BM25 can match on
    it") — raw ``key: value`` lines above the section body."""
    if not meta:
        return ""
    lines = []
    for key, value in meta.items():
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        lines.append(f"{key}: {value}")
    return "\n".join(lines) + "\n\n"


# ---------------------------------------------------------------------------
# Source 1: runbooks
# ---------------------------------------------------------------------------


def _collect_runbook_docs(rag_dir: Path) -> list[Doc]:
    if not rag_dir.is_dir():
        raise FileNotFoundError(f"runbook directory not found: {rag_dir}")
    docs: list[Doc] = []
    for path in sorted(rag_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        meta, body = _split_frontmatter(text)
        prefix = _frontmatter_prefix(meta)
        chunks = [
            Chunk(section=section, body=prefix + raw, meta=dict(meta))
            for section, raw in _split_sections(body)
        ]
        docs.append(
            Doc(
                doc_id=path.name,  # stable slug: the runbook filename
                source_kind="runbook",
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                chunks=chunks,
            )
        )
    return docs


# ---------------------------------------------------------------------------
# Source 2: chaos/failure signatures (AST-parsed — no import of chaos/)
# ---------------------------------------------------------------------------

_SCENARIO_PREFIX = "scenario_"
# Signal literals the scenarios report. The real corpus is single-dot
# (span.slow_query, cache.stale_read); the class also allows nested dots so
# a future span.db.query_timeout is indexed rather than silently dropped.
_SIGNAL_RE = re.compile(r"^(span|cache)\.[A-Za-z0-9_.]+$")


def _find_chaos_harness(explicit: Path | None) -> Path | None:
    """Locate ``chaos/harness.py``: package-relative first (the repo layout
    is fixed), then cwd-relative (CLI runs from anywhere)."""
    if explicit is not None:
        return explicit
    here = Path(__file__).resolve()
    candidates = [
        here.parents[4] / "chaos" / "harness.py",  # services/aiops-sentinel/aiops_sentinel/rag/index.py -> repo root
        Path.cwd() / "chaos" / "harness.py",
        Path.cwd().parent / "chaos" / "harness.py",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _collect_chaos_docs(harness_path: Path | None) -> list[Doc]:
    """One doc per ``scenario_*`` function: name, docstring (the injected
    fault + expected symptoms), and the ``span.*``/``cache.*`` signal
    literals the scenario reports."""
    if harness_path is None or not harness_path.is_file():
        raise FileNotFoundError(f"chaos harness not found: {harness_path}")
    source = harness_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    file_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    docs: list[Doc] = []
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if not node.name.startswith(_SCENARIO_PREFIX):
            continue
        name = node.name[len(_SCENARIO_PREFIX):]
        docstring = (ast.get_docstring(node) or "").strip()
        signals = sorted(
            {
                n.value
                for n in ast.walk(node)
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and _SIGNAL_RE.match(n.value)
            }
        )
        body_lines = [f"Chaos scenario: {name}"]
        if docstring:
            body_lines.append(docstring)
        if signals:
            body_lines.append("Declared signals: " + ", ".join(signals))
        docs.append(
            Doc(
                doc_id=name,  # stable slug: the chaos scenario name
                source_kind="chaos_signature",
                content_hash=file_hash,  # the harness file is the source
                chunks=[
                    Chunk(
                        section="signature",
                        body="\n".join(body_lines),
                        meta={"scenario": name, "expected_signals": signals},
                    )
                ],
            )
        )
    if not docs:
        raise ValueError(f"no scenario_* functions found in {harness_path}")
    return docs


# ---------------------------------------------------------------------------
# Source 3: historical resolutions (openwindow poll + evidence endpoint)
# ---------------------------------------------------------------------------


def _incident_docs(incidents: list[dict]) -> list[Doc]:
    """Pure transform — EXECUTED incidents only (module docstring: the
    RESOLVED→EXECUTED vocabulary judgment). Identity fields drive the fp
    (``handlers._incident_fp``, the single derivation); two incidents with
    the same identity collapse to one doc (first wins — same identity means
    same knowledge).

    ``raw_log`` provenance (v9): the fetch path attaches it per incident
    from the evidence endpoint (``_fetch_raw_log`` — best-effort, never
    raises); an injected list (tests) may carry the key directly, which is
    structurally identical to what the fetch path produces. Absent/empty/
    pruned → the doc carries an explicit "unavailable" marker instead of an
    excerpt (the v9 delta: omitted AND marked, never fabricated), and the
    incident's other fields still contribute.
    """
    docs: list[Doc] = []
    seen: set[str] = set()
    for inc in incidents:
        if not isinstance(inc, dict):
            continue
        if str(inc.get("status") or "") != "EXECUTED":
            continue
        fp = _incident_fp(inc)
        doc_id = f"incident:{fp}"
        if doc_id in seen:
            continue
        seen.add(doc_id)
        root_cause = str(inc.get("root_cause") or "").strip()
        target = str(inc.get("target_resource") or "").strip()
        raw_log = str(inc.get("raw_log") or "").strip()
        body_lines = [
            f"Resolved incident {inc.get('id')}: {root_cause}",
            f"Target resource: {target}",
            "Status: EXECUTED (remediation executed)",
        ]
        if raw_log:
            body_lines.append("Raw log excerpt: " + raw_log[:400])
        else:
            # v9 delta: pruned/never-stored/unreachable degrades to an
            # OMITTED-AND-MARKED excerpt — the marker is honest knowledge
            # ("no usable log text"), never fabricated log content.
            body_lines.append("Raw log excerpt: unavailable")
        meta = {
            "incident_id": inc.get("id"),
            "status": "EXECUTED",
            "confidence": inc.get("confidence"),
            "created_at": str(inc.get("created_at") or ""),
        }
        body = "\n".join(body_lines)
        # The hash covers what is indexed: body carries root_cause/target/
        # raw_log, meta carries the rest — a changed incident refreshes.
        content_hash = hashlib.sha256(
            (body + json.dumps(meta, sort_keys=True, default=str)).encode("utf-8")
        ).hexdigest()
        docs.append(
            Doc(
                doc_id=doc_id,
                source_kind="incident_resolution",
                content_hash=content_hash,
                chunks=[Chunk(section="resolution", body=body, meta=meta)],
            )
        )
    return docs


async def _fetch_incident_docs(
    settings: Settings, client: httpx.AsyncClient | None = None
) -> list[Doc]:
    """openwindow's read surface (v9): the light poll — the same endpoint the
    tools use — PLUS the per-incident evidence endpoint for raw logs (the
    v8 poll trim left ``raw_log`` off the poll wire). No timeout wrap: this
    is a READ at index-build time, and the whole source is best-effort
    anyway (D14's timeout discipline pins mutating calls).

    Evidence fetches are PER-INCIDENT best-effort and only for incidents
    that become docs (EXECUTED) — a dead/unreachable evidence endpoint
    degrades that incident's excerpt to the "unavailable" marker, never the
    source (``_fetch_raw_log`` never raises; the delta pins that an
    unreachable endpoint SHALL NOT fail the corpus build).

    ``client`` is a constructor-injected double per D12 (tests arm poll +
    evidence routes on a MockTransport client); ``None`` owns a real client.
    """
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient()
    try:
        resp = await client.get(f"{settings.OPENWINDOW_URL}/dashboard/data/")
        resp.raise_for_status()
        data = resp.json()
        incidents = data.get("incidents") if isinstance(data, dict) else None
        if not isinstance(incidents, list):
            raise ValueError("openwindow /dashboard/data/ returned no incidents list")
        selected = [
            inc
            for inc in incidents
            if isinstance(inc, dict) and str(inc.get("status") or "") == "EXECUTED"
        ]
        logs = await asyncio.gather(
            *(
                _fetch_raw_log(client, settings.OPENWINDOW_URL, inc.get("id"))
                for inc in selected
            )
        )
        for inc, text in zip(selected, logs):
            inc["raw_log"] = text  # the transform reads one shape, both paths
        return _incident_docs(incidents)
    finally:
        if owns_client:
            await client.aclose()


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


async def _count(db: aiosqlite.Connection, sql: str) -> int:
    async with db.execute(sql) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _replace_source(db: aiosqlite.Connection, kind: SourceKind, docs: list[Doc]) -> None:
    """Wholesale drop-and-reinsert for ONE source (design: drop-and-reinsert
    beats incremental diffing at this scale). Chunks are deduped by
    content-derived id — identical sections within a doc would otherwise
    duplicate search results."""
    await db.execute(
        "DELETE FROM rag_chunks WHERE doc_id IN "
        "(SELECT doc_id FROM rag_docs WHERE source_kind = ?)",
        (kind,),
    )
    await db.execute("DELETE FROM rag_docs WHERE source_kind = ?", (kind,))
    now = utc_now_text()
    for doc in docs:
        await db.execute(
            "INSERT INTO rag_docs (doc_id, source_kind, content_hash, indexed_at) "
            "VALUES (?, ?, ?, ?)",
            (doc.doc_id, doc.source_kind, doc.content_hash, now),
        )
        seen_chunk_ids: set[str] = set()
        for chunk in doc.chunks:
            cid = chunk_id_for(doc.doc_id, chunk.section, chunk.body)
            if cid in seen_chunk_ids:
                continue
            seen_chunk_ids.add(cid)
            await db.execute(
                "INSERT INTO rag_chunks (chunk_id, doc_id, section, body, meta_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    cid,
                    doc.doc_id,
                    chunk.section,
                    chunk.body,
                    json.dumps(chunk.meta, sort_keys=True, default=str),
                ),
            )
    await db.commit()


async def build_rag_index(
    db: aiosqlite.Connection,
    settings: Settings,
    *,
    runbooks_dir: Path | str | None = None,
    chaos_path: Path | str | None = None,
    incidents: list[dict] | None = None,
    http_client: httpx.AsyncClient | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Build/refresh the index; returns ``{docs, chunks, sources_failed}``
    (the reindex endpoint + CLI contract).

    Injection points (constructor-injected doubles per D12 — tests never
    patch internals): ``runbooks_dir``/``chaos_path`` override corpus
    discovery; ``incidents`` replaces the ENTIRE openwindow interaction
    (poll + evidence fetches) with a prepared incident list — dicts may
    carry ``raw_log`` directly, exactly as the fetch path attaches it
    (``None`` = fetch); ``http_client`` doubles the HTTP transport of the
    fetch path only. Best-effort per source — READ faults AND write faults
    (v9 m12: a failing INSERT rolls back and reports the source failed,
    never raises); per-source replacement; unchanged sources skip their
    rewrite unless ``force``.
    """
    rag_dir = (
        Path(runbooks_dir)
        if runbooks_dir is not None
        else Path(__file__).resolve().parent / "runbooks"
    )
    chaos_file = Path(chaos_path) if chaos_path is not None else _find_chaos_harness(None)

    # (source_kind, docs | None) — None means the source FAILED this build.
    sources: list[tuple[SourceKind, list[Doc] | None]] = []

    try:
        sources.append(("runbook", _collect_runbook_docs(rag_dir)))
    except Exception as exc:
        log.warning("RAG source degraded (runbook): %s", exc)
        sources.append(("runbook", None))

    try:
        sources.append(("chaos_signature", _collect_chaos_docs(chaos_file)))
    except Exception as exc:
        log.warning("RAG source degraded (chaos_signature): %s", exc)
        sources.append(("chaos_signature", None))

    try:
        if incidents is not None:
            sources.append(("incident_resolution", _incident_docs(incidents)))
        else:
            sources.append(
                ("incident_resolution", await _fetch_incident_docs(settings, client=http_client))
            )
    except Exception as exc:
        log.warning("RAG source degraded (incident_resolution): %s", exc)
        sources.append(("incident_resolution", None))

    existing: dict[str, tuple[str, str]] = {}  # doc_id -> (source_kind, content_hash)
    async with db.execute("SELECT doc_id, source_kind, content_hash FROM rag_docs") as cur:
        for row in await cur.fetchall():
            existing[row[0]] = (row[1], row[2])

    sources_failed: list[str] = []
    for kind, docs in sources:
        if docs is None:
            # Non-destructive degradation: keep this source's existing rows.
            sources_failed.append(kind)
            continue
        existing_for_kind = {did: h for did, (k, h) in existing.items() if k == kind}
        new_map = {d.doc_id: d.content_hash for d in docs}
        if not force and new_map == existing_for_kind:
            continue  # unchanged — no rewrite, no churn
        try:
            await _replace_source(db, kind, docs)
        except Exception as exc:
            # v9 m12: a WRITE fault degrades per source exactly like a read
            # fault — rollback restores this source's pre-build rows (the
            # delete-and-insert is one uncommitted transaction), the source
            # is reported failed, and build_rag_index never raises. The
            # reindex endpoint's "a degraded corpus is never a 5xx" promise
            # covers the write leg (locked/corrupt/full db), not just the
            # corpus-discovery leg.
            log.warning(
                "RAG write fault (%s) — rows kept as-is, source failed: %s",
                kind,
                exc,
            )
            try:
                await db.rollback()
            except Exception:
                log.warning("rollback after write fault (%s) failed", kind)
            sources_failed.append(kind)

    return {
        "docs": await _count(db, "SELECT COUNT(*) FROM rag_docs"),
        "chunks": await _count(db, "SELECT COUNT(*) FROM rag_chunks"),
        "sources_failed": sources_failed,
    }


# ---------------------------------------------------------------------------
# Retrieval — Fts5Retriever (the v2 default) + the Embedder escape hatch
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def sanitize_query(query: str) -> str | None:
    """The D5 sanitizer — raw text NEVER reaches MATCH. Extract
    ``[A-Za-z0-9_]`` runs, phrase-quote each, OR-join.

    Why OR and not AND: an AND-join demands every term appear in one chunk,
    and the corpus coverage is uneven (only ``db_latency.md`` carries literal
    signature tokens today), so AND would silently return empty result sets —
    zero retrieved chunks means zero citations, which D8 routes to
    MANUAL_REVIEW: a recall miss would STALL the pipeline instead of
    degrading it. OR-join lets partial matches surface, and bm25 still ranks
    documents containing MORE terms higher.

    Hostile signatures are neutralized, not escaped: ``pg_sleep(5)`` yields
    the tokens ``pg_sleep`` and ``5``, each phrase-quoted — and the phrase
    ``"pg_sleep"`` still matches, because FTS5 tokenizes phrase contents the
    same way it tokenizes the index (unicode61 treats the underscore as a
    separator, so both sides reduce to ``pg``+``sleep``). ``a"b`` yields
    ``a``/``b`` (quotes cannot survive the token regex; the ``""`` doubling
    is defense-in-depth), a leading ``-``/``:`` contributes nothing, and
    ``AND``/``OR``/``NOT`` become quoted literal terms — an operator keyword
    only has meaning BETWEEN quoted terms.

    Returns ``None`` when the query has no tokens — an empty MATCH expression
    is an FTS5 syntax error, so "no tokens" means "no retrieval", never a
    query.
    """
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return None
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


class Fts5Retriever:
    """D5 default retriever — satisfies the ``tools.registry.Retriever``
    protocol (same protocol as the 4.1 stub; no handler change).

    Scoring: ``bm25()`` returns NEGATIVE values (more negative = better), so
    ``ORDER BY bm25 ASC`` and the display score normalizes with
    ``1 / (1 + abs(bm25))`` into 0..1. ``source_kind`` comes from the
    ``rag_docs`` join (the chunks table is UNINDEXED-only metadata)."""

    def __init__(self, db: aiosqlite.Connection, *, top_k: int = 5) -> None:
        self._db = db
        self._top_k = top_k

    async def search(self, query: str, k: int | None = None) -> list[RetrievedChunk]:
        match = sanitize_query(query)
        if match is None:
            return []
        limit = self._top_k if k is None else k
        sql = (
            "SELECT rag_chunks.chunk_id, rag_chunks.doc_id, rag_chunks.section,"
            "       rag_chunks.body, rag_chunks.meta_json, rag_docs.source_kind,"
            "       bm25(rag_chunks) AS rank"
            "  FROM rag_chunks"
            "  JOIN rag_docs ON rag_docs.doc_id = rag_chunks.doc_id"
            " WHERE rag_chunks MATCH ?"
            " ORDER BY rank ASC"
            " LIMIT ?"
        )
        async with self._db.execute(sql, (match, limit)) as cur:
            rows = await cur.fetchall()
        chunks: list[RetrievedChunk] = []
        for row in rows:
            # SELECT order: chunk_id, doc_id, section, body, meta_json,
            # source_kind, bm25 rank — the rank is LAST (index 6).
            try:
                meta = json.loads(row[4]) if row[4] else {}
            except (TypeError, ValueError):
                meta = {}
            chunks.append(
                RetrievedChunk(
                    chunk_id=row[0],
                    doc_id=row[1],
                    section=row[2],
                    body_excerpt=row[3][:240],
                    score=1.0 / (1.0 + abs(row[6])),
                    source_kind=row[5],
                    meta=meta if isinstance(meta, dict) else {},
                )
            )
        return chunks


class Embedder(Protocol):
    """D5 escape hatch — DOCUMENTED, NOT BUILT in v2 (no embedding model on
    the server; the corpus doesn't justify one; loading one competes with
    the chat model under the one-model-at-a-time constraint, D1).

    Trigger to build ``VectorRetriever``: corpus > ~200 chunks, OR certify's
    retrieval-eval sample shows lexical recall missing paraphrased queries.
    sqlite-vec *installs anyway* — a hard transitive dep of
    langgraph-checkpoint-sqlite — but is an unused native extension in the
    tree; documented so no reader concludes from "no vector search" that it
    is absent."""

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


# ---------------------------------------------------------------------------
# Citation validation (D5 pillar A)
# ---------------------------------------------------------------------------


async def _chunk_body(db: aiosqlite.Connection, chunk_id: str) -> str | None:
    """The FULL body from the index — the verification surface. (The
    retriever's ``body_excerpt`` is 240 chars; a quote past that would fail
    verification against an excerpt, so the validator reads ``rag_chunks``
    directly. chunk_id is UNINDEXED — a small-corpus full scan, by design.)"""
    async with db.execute(
        "SELECT body FROM rag_chunks WHERE chunk_id = ?", (chunk_id,)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class CitationValidation:
    """Validator output: kept citations (passing chunk citations flipped to
    ``verified=True``), the post-halving confidence, and the drop reasons
    (logged)."""

    citations: list[Citation]
    confidence: float
    dropped: list[str]


async def validate_citations(
    db: aiosqlite.Connection, citations: list[Citation], confidence: float
) -> CitationValidation:
    """A chunk citation verifies iff its ``chunk_id`` exists in the index AND
    its quote appears verbatim in the chunk's full body. Per dropped
    citation: drop + halve confidence (logged) — each hallucination costs
    half, so repeated drift compounds downward instead of riding one
    citation's worth of trust.

    Judgment calls (flagged in tasks.md): an EMPTY/whitespace quote drops —
    ``"" in body`` is vacuously true, and a vacuous quote is not evidence.
    Trace/log citations pass through unchanged (v1 behavior): they never
    verify and never halve. The all-runbook-citations-failed downgrade to
    MANUAL_REVIEW is ``diagnose_rca``'s (Task 5.3) — the validator reports,
    the graph decides."""
    kept: list[Citation] = []
    dropped: list[str] = []
    new_confidence = confidence
    for citation in citations:
        if citation.kind != "chunk":
            kept.append(citation)  # trace/log pass through unchanged
            continue
        quote = (citation.quote or "").strip()
        if not quote:
            dropped.append(
                f"citation {citation.ref}: empty quote (vacuous, not evidence)"
            )
            new_confidence *= 0.5
            continue
        body = await _chunk_body(db, citation.ref)
        if body is None:
            dropped.append(f"citation {citation.ref}: chunk id not in the index")
            new_confidence *= 0.5
            continue
        if quote not in body:
            dropped.append(f"citation {citation.ref}: quote not found in chunk body")
            new_confidence *= 0.5
            continue
        kept.append(citation.model_copy(update={"verified": True}))
    for reason in dropped:
        log.warning("citation validation: %s — dropped, confidence halved", reason)
    return CitationValidation(
        citations=kept, confidence=new_confidence, dropped=dropped
    )
