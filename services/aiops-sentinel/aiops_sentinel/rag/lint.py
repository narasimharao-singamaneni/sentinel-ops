"""Task 7.1 — corpus coverage lint (D5's checked precondition).

D5 makes corpus coverage a CHECKED precondition, not an assumption: FTS5's
unicode61 tokenizer keeps compounds whole (probe-verified: ``'pool'`` does
not match text containing ``ConnectionPoolError``), so a query tokenized
from ``error_signature`` only hits runbook text containing the SAME whole
token — and a recall miss is QUIET (missing citations, never bad ones).
The lint enforces the spec's coverage rule (rca-pipeline):

    every runbook's chunk set contains its canonical ``error_signature``
    token(s) OR ≥3 ``symptom_keywords``.

It checks the REAL chunk machinery (``_collect_runbook_docs`` — the same
builder ``build_rag_index`` uses, frontmatter surfaced into chunk bodies)
with the REAL query-side tokenizer (``_TOKEN_RE``), so a runbook can only
pass by being recallable through the surface retrieval actually queries.
Two consumers, one implementation: the ``test_rag`` corpus lint (the spec
places the enforcement in the test suite) and certify's PREFLIGHT gate
(certify refuses to run live proofs against a corpus that silently misses
recall).

Case-insensitivity mirrors FTS5: unicode61 matching is case-insensitive,
so token containment is too. One deliberate strictness: ``_TOKEN_RE``
keeps ``pg_sleep`` whole while unicode61 splits it into ``pg``+``sleep``
on BOTH sides — a query token and its corpus occurrence reduce alike, so
containment stays faithful for underscore compounds; a runbook relying on
split-token matching alone would need keywords instead (and the seeded
corpus carries both).
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

# Same-package siblings, imported private on purpose: the lint must check
# the REAL corpus machinery — the exact builder build_rag_index uses and
# the exact tokenizer the D5 sanitizer queries with. A parallel
# reimplementation would lint a corpus that is not the one retrieval sees.
from .index import _TOKEN_RE, _collect_runbook_docs

# Canonical error_signature token vocabulary (D5): the signature-shaped
# tokens this system's canonical error signatures carry. Provenance: the
# design's corpus-uniformity enumeration ("only db_latency.md carries
# literal ConnectionPoolError/TimeoutError/pg_sleep tokens") plus
# DB_QUERY_TIMEOUT — the literal token in person-api's 504 detail text
# ("...exceeded DB_QUERY_TIMEOUT"). A NEW canonical signature extends this
# set in the same commit that introduces it: the lint fails loudly
# otherwise, which is the point.
CANONICAL_SIGNATURE_TOKENS: frozenset[str] = frozenset(
    {
        "ConnectionPoolError",
        "TimeoutError",
        "pg_sleep",
        "DB_QUERY_TIMEOUT",
    }
)

MIN_SYMPTOM_KEYWORDS = 3


class LintFinding(NamedTuple):
    """One failing runbook: ``doc_id`` + a human-readable ``reason``."""

    doc_id: str
    reason: str


def default_runbooks_dir() -> Path:
    """The shipped corpus location — mirrors build_rag_index's default
    (package-relative ``rag/runbooks/``), so tests and certify lint the
    same docs retrieval indexes."""
    return Path(__file__).resolve().parent / "runbooks"


def lint_runbook_coverage(rag_dir: Path) -> list[LintFinding]:
    """One finding per runbook failing the coverage rule; ``[]`` = pass.

    Branch A — the chunk text contains at least one canonical
    ``error_signature`` token (whole-token, case-insensitive).

    Branch B — the frontmatter seeds ≥3 ``symptom_keywords`` AND every
    keyword's tokens are actually present in the chunk text. The
    frontmatter prefix IS the searchable surface (D5: "surfaced in the
    chunk text so BM25 can match on it"), so this half also guards the
    surfacing machinery: break it and keywords silently stop being
    recallable — exactly the quiet failure this lint exists to catch.
    """
    findings: list[LintFinding] = []
    for doc in _collect_runbook_docs(rag_dir):
        if not doc.chunks:
            findings.append(LintFinding(doc.doc_id, "no chunks — nothing to recall"))
            continue

        chunk_text = "\n\n".join(chunk.body for chunk in doc.chunks)
        tokens = {token.lower() for token in _TOKEN_RE.findall(chunk_text)}

        # Branch A: canonical signature tokens, whole-token containment.
        if any(token.lower() in tokens for token in CANONICAL_SIGNATURE_TOKENS):
            continue

        # Branch B: ≥3 keyword entries, each actually recallable in the
        # chunk text (the surfaced prefix carries them — verify, don't
        # assume). Non-tokenizable entries (e.g. punctuation-only) never
        # count: they contribute nothing to a BM25 query.
        keywords = doc.chunks[0].meta.get("symptom_keywords")
        present: list[str] = []
        if isinstance(keywords, list):
            for keyword in keywords:
                keyword = str(keyword).strip()
                keyword_tokens = [t.lower() for t in _TOKEN_RE.findall(keyword)]
                if keyword and keyword_tokens and all(t in tokens for t in keyword_tokens):
                    present.append(keyword)
        if len(present) >= MIN_SYMPTOM_KEYWORDS:
            continue

        findings.append(
            LintFinding(
                doc.doc_id,
                "no canonical error_signature token in the chunk set "
                f"({', '.join(sorted(CANONICAL_SIGNATURE_TOKENS))}) and only "
                f"{len(present)} of ≥{MIN_SYMPTOM_KEYWORDS} symptom_keywords "
                "recallable — signature-shaped queries would silently miss it",
            )
        )
    return findings
