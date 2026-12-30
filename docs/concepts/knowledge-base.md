# The Knowledge Base

The knowledge base is Sentinel's retrieval layer: an SQLite FTS5 lexical index over runbooks, chaos/failure signatures, and historical resolutions, plus the citation validator that decides which LLM-cited chunks actually count as evidence. Source: `services/aiops-sentinel/aiops_sentinel/rag/index.py` (724 lines), schema in `store/db.py`. Design decision D5; the retrieval-eval and no-vector-search rationale live in [architecture.md](../dev/architecture.md).

The module docstring states the scope:

```python
"""Runbook RAG index (D5, Task 5.2) — FTS5 lexical retrieval, stable chunk
ids, source-degraded builds, and the verified-citation validator.

Corpus sources (design D5): runbooks (``rag/runbooks/*.md``, migrated from
the v1 service-root ``runbooks/`` — move, not duplicate), chaos/failure
signatures generated from ``chaos/`` scenario definitions (AST-parsed from
the harness — name, injected fault, expected symptoms; no import of the
chaos package), and historical resolutions from openwindow's
``/dashboard/data/`` poll plus the per-incident raw-log evidence endpoint
(v9 — the v8 poll trim left ``raw_log`` off the poll wire).
"""
```

## Storage

Two tables (`store/db.py` DDL, verbatim):

```sql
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
```

Only `body` is indexed (the ranked text); everything else is `UNINDEXED` metadata. The porter+unicode61 tokenizer gives stemming and word-splitting — a probe-verified choice on host sqlite 3.51.0.

## Chunk ids are content-derived

```python
def chunk_id_for(doc_id: str, section: str, body: str) -> str:
    """The design's stable id: ``sha256(doc_id + section + body)[:16]`` —
    literal concatenation, deterministic across rebuilds."""
    return hashlib.sha256((doc_id + section + body).encode("utf-8")).hexdigest()[:16]
```

Determinism has two payoffs: a forced rebuild with unchanged content yields identical ids (so citations keep resolving), and identical sections within a doc dedupe instead of doubling search results.

## Source 1: runbooks

`rag/runbooks/*.md`, four files today:

```text
services/aiops-sentinel/aiops_sentinel/rag/runbooks/
  cache_staleness.md
  db_latency.md
  default_fallback.md
  pool_exhaustion.md
```

Each file is frontmatter + markdown body. `doc_id` is the filename (stable slug); one chunk per `##`/`###` section, with the frontmatter surfaced **into** the chunk text so BM25 can match on it:

```python
def _frontmatter_prefix(meta: dict[str, Any]) -> str:
    """Frontmatter surfaced INTO the chunk text (D5: "so BM25 can match on
    it") — raw ``key: value`` lines above the section body."""
```

A real frontmatter block (`cache_staleness.md`):

```markdown
---
manual_triage_base_minutes: 120
symptom_keywords: [stale, stale_read, divergence, invalidation]
---
```

Parsing rules (`_split_frontmatter`, `_split_sections`):

- Frontmatter is `---`-delimited `key: value` lines only — no YAML dependency. Values coerce to `[a, b]` lists, ints, floats, else strings (`_coerce_meta_value`). Unterminated blocks degrade to plain body, never crash the build.
- Sections split on `##`/`###` headings; the raw text **includes its heading line** (verbatim-ness matters for citation quotes). `####` and deeper stay inside their parent section.
- The H1 preamble before the first heading becomes a `"(preamble)"` chunk — the doc title is searchable text BM25 should see.

## Source 2: chaos signatures (AST-parsed)

One doc per `scenario_*` function in `chaos/harness.py` — parsed with `ast`, never imported (the chaos package is test-harness territory; importing it would couple the service to test code):

```python
def _collect_chaos_docs(harness_path: Path | None) -> list[Doc]:
    """One doc per ``scenario_*`` function: name, docstring (the injected
    fault + expected symptoms), and the ``span.*``/``cache.*`` signal
    literals the scenario reports."""
```

The harness is located package-relative first (the repo layout is fixed), then cwd-relative (the CLI runs from anywhere). Signal literals must match `^(span|cache)\.[A-Za-z0-9_.]+$` — the real corpus is single-dot (`span.slow_query`, `cache.stale_read`); nested dots are allowed so a future `span.db.query_timeout` indexes rather than silently drops. Each doc is one `signature` chunk:

```python
        body_lines = [f"Chaos scenario: {name}"]
        if docstring:
            body_lines.append(docstring)
        if signals:
            body_lines.append("Declared signals: " + ", ".join(signals))
```

A harness with zero `scenario_*` functions is a source failure (`ValueError`), not a silent empty corpus.

## Source 3: historical resolutions

From openwindow — the light `/dashboard/data/` poll plus the per-incident evidence endpoint for raw logs. The transform is pure:

```python
def _incident_docs(incidents: list[dict]) -> list[Doc]:
    """Pure transform — EXECUTED incidents only (module docstring: the
    RESOLVED→EXECUTED vocabulary judgment). Identity fields drive the fp
    (``handlers._incident_fp``, the single derivation); two incidents with
    the same identity collapse to one doc (first wins — same identity means
    same knowledge).
    ...
    """
```

Key facts:

- **Only `EXECUTED` incidents become docs.** The design said "RESOLVED", but openwindow has no such status — `EXECUTED` (remediation executed) is the closest terminal state, and it is what this source indexes. Note: `rag/index.py`'s docstring still cites the stale four-value vocabulary (`NEW/APPROVED/EXECUTED/DUPLICATE_IGNORED`) — v6 removed `APPROVED` and `DUPLICATE_IGNORED`, leaving `NEW`/`EXECUTED`. The filter itself (`status == "EXECUTED"`) is unaffected; only the comment is stale. See the inconsistencies list in [scripts-and-operations.md](../reference/scripts-and-operations.md).
- **One derivation of the fingerprint.** `_incident_fp` (from `tools/handlers.py`) drives `doc_id = f"incident:{fp}"` — the RAG doc ids and the tool-side `IncidentFp.fp` can never drift apart. The module docstring calls this out:

```python
from ..tools.handlers import (  # single derivations — the RAG doc ids and
    _fetch_raw_log,  # the tool-side IncidentFp.fp can never drift apart;
    _incident_fp,  # and the evidence fetch shares ONE degradation policy.
)
```

- **Raw logs are omitted-and-marked, never fabricated** (the v9 delta):

```python
        if raw_log:
            body_lines.append("Raw log excerpt: " + raw_log[:400])
        else:
            # v9 delta: pruned/never-stored/unreachable degrades to an
            # OMITTED-AND-MARKED excerpt — the marker is honest knowledge
            # ("no usable log text"), never fabricated log content.
            body_lines.append("Raw log excerpt: unavailable")
```

Evidence fetches are per-incident best-effort (`_fetch_raw_log` never raises) and only for incidents that become docs — a dead evidence endpoint degrades one excerpt, never the source.

## Build policy

`build_rag_index` runs at startup (best-effort, in the lifespan) and on demand (`POST /api/v1/rag/reindex`, CLI). Per-source, never global:

```python
Build policy: best-effort PER SOURCE — a failed source degrades to "nothing
new" with a warning and NEVER blocks startup. Degradation is also
non-destructive: a failed source keeps its existing indexed rows (an
openwindow blip must not erase the incident corpus). Within a source, a
rebuild is wholesale drop-and-reinsert when any content_hash changed (the
corpus is small; incremental diffing would be more code for no gain); an
unchanged source skips its rewrite entirely. ``force=True`` (the reindex
endpoint + CLI) always rebuilds — chunk ids are content-derived, so a
forced rebuild with unchanged content yields identical ids.
```

The per-source loop makes both legs safe:

```python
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
            # is reported failed, and build_rag_index never raises. ...
```

Read faults (corpus discovery, openwindow poll) and write faults (locked/corrupt/full db) degrade identically — the "a degraded corpus is never a 5xx" promise covers both. The return value is the reindex endpoint's contract:

```python
    return {
        "docs": await _count(db, "SELECT COUNT(*) FROM rag_docs"),
        "chunks": await _count(db, "SELECT COUNT(*) FROM rag_chunks"),
        "sources_failed": sources_failed,
    }
```

Degradation stays visible after startup, too: `/health` reports `rag_index_by_source` (a source that failed at build time is absent from the map) — see [observability.md](observability.md).

## Retrieval: sanitize, then FTS5

The query `correlate_and_retrieve` builds is a raw string; **raw text never reaches `MATCH`**. The sanitizer extracts `[A-Za-z0-9_]` runs, phrase-quotes each, and OR-joins:

```python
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
    separator, so both sides reduce to ``pg``+``sleep``). ...

    Returns ``None`` when the query has no tokens — an empty MATCH expression
    is an FTS5 syntax error, so "no tokens" means "no retrieval", never a
    query.
    """
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return None
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)
```

Injection is neutralized structurally: quotes cannot survive the token regex (the `""` doubling is defense-in-depth), operator keywords (`AND`/`OR`/`NOT`) become quoted literal terms, and a leading `-`/`:` contributes nothing.

The retriever itself (`Fts5Retriever`, satisfying the `tools.registry.Retriever` protocol — same protocol as the original stub, no handler change):

```python
class Fts5Retriever:
    """D5 default retriever — satisfies the ``tools.registry.Retriever``
    protocol (same protocol as the 4.1 stub; no handler change).

    Scoring: ``bm25()`` returns NEGATIVE values (more negative = better), so
    ``ORDER BY bm25 ASC`` and the display score normalizes with
    ``1 / (1 + abs(bm25))`` into 0..1. ``source_kind`` comes from the
    ``rag_docs`` join (the chunks table is UNINDEXED-only metadata)."""
```

Each hit becomes a `RetrievedChunk` with `body_excerpt` = first 240 chars of the body — enough for the prompt and the dashboard, deliberately **not** enough for citation verification (see below).

### The vector escape hatch (documented, not built)

```python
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
```

sqlite-vec being present in the dependency tree is a transitive artifact — not a half-built feature.

## Citation validation

The other half of D5. A chunk citation verifies iff its `chunk_id` exists in the index **and** its quote appears verbatim in the chunk's full body:

```python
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
```

Two design points:

1. **The verification surface is the full body, not the excerpt.** `_chunk_body` reads `rag_chunks.body` directly, because `RetrievedChunk.body_excerpt` carries only 240 chars — a quote past that would fail against an excerpt. `chunk_id` is `UNINDEXED`, so the lookup is a small-corpus full scan, by design.
2. **Separation of powers.** The validator reports (`CitationValidation`: kept citations with `verified=True` flipped, post-halving confidence, drop reasons); `diagnose_rca` decides what a failed validation means (forced `manual_review` when all chunk citations died). The halving arithmetic then feeds the policy table — see [policy-gate.md](policy-gate.md) row 5.

## Data flow

```mermaid
graph TD
    subgraph Build["build_rag_index (startup + POST /api/v1/rag/reindex)"]
        RB[runbooks/*.md<br/>frontmatter + sections] --> COL1[_collect_runbook_docs]
        CH[chaos/harness.py<br/>scenario_* functions] --> AST[ast.parse] --> COL2[_collect_chaos_docs]
        OW[openwindow<br/>/dashboard/data/ + evidence endpoint] --> COL3[_incident_docs<br/>EXECUTED only]
        COL1 --> SRC{content_hash<br/>changed?}
        COL2 --> SRC
        COL3 --> SRC
        SRC -->|yes| REPL[_replace_source<br/>drop-and-reinsert per source]
        SRC -->|no| SKIP[skip — no churn]
        REPL --> T[(rag_docs + rag_chunks<br/>FTS5)]
    end
    subgraph Serve["retrieval + validation (per analysis)"]
        Q[symptom terms<br/>signature + variants + service + endpoint] --> SAN[sanitize_query<br/>OR-join quoted tokens] --> T
        T --> BM[Fts5Retriever<br/>bm25 ASC, 1/(1+abs) score]
        BM --> CH2[RetrievedChunk x top_k<br/>240-char excerpts]
        CH2 --> PROMPT[diagnose_rca prompt]
        PROMPT --> VAL[validate_citations<br/>chunk_id exists + quote verbatim in FULL body]
        VAL -->|pass| V[verified=True]
        VAL -->|fail| DROP[dropped + confidence halved]
    end
```

## Where to learn more

| Topic | Doc |
|---|---|
| How citations halve confidence and force downgrades | [rca-pipeline.md](rca-pipeline.md) |
| How the halved confidence routes (table rows 5-7) | [policy-gate.md](policy-gate.md) |
| `rag_index_by_source` in `/health`, degraded-source visibility | [observability.md](observability.md) |
| Reindex endpoint + CLI operations | [scripts-and-operations.md](../reference/scripts-and-operations.md) |
| Test coverage of the index + validator | [testing-strategy.md](../testing/testing-strategy.md) |
| Design decision D5 rationale | [architecture.md](../dev/architecture.md) |