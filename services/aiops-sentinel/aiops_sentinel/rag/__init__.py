"""Runbook RAG (D5, Task 5.2) — FTS5 lexical retrieval over the corpus.

Corpus sources: the runbooks in ``rag/runbooks/`` (migrated from the v1
service-root ``runbooks/`` — move, not duplicate), chaos/failure signatures
generated from ``chaos/`` scenario definitions, and historical resolutions
(openwindow incidents; see ``index.py`` for the status-vocabulary note).
Lexical only in v2 — the ``Embedder`` protocol in ``index.py`` is the
documented escape hatch, not built code.
"""
