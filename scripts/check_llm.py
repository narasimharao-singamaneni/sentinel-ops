"""Live LLM output probe (llm-output-boundary, design D3) — pre-demo /
pre-release gate for the output boundary.

Exercises the PRODUCTION LLM path against the configured endpoint with no
mocks and no flags: the real ``QwenStructuredLLM.complete_structured``
(in-band schema delivery, raw-completion JSON extraction, placeholder
guards) plus the real ``validate_citations`` against a read-only open of
the live state DB. A fixed synthetic 503 pool-exhaustion incident plus one
runbook chunk from the live RAG index ride the exact production message
shape, so what this validates is the same call ``diagnose_rca`` makes.

Exit contract (the 1-vs-2 split is the point — an outage and a degeneracy
demand different operator responses):

  0  healthy — parseable, non-placeholder RCA with >=1 chunk citation
     surviving citation validation; prints action + verified quote
  1  degenerate/invalid output — server answered, boundary failed
     (unparseable, placeholder, or no verified chunk citation); prints
     which check failed and the drop reasons
  2  server unreachable/timeout — LLMUnavailable reason llm_unavailable
     or timeout; NOT a model failure
  3  environment error — missing index/DB file, no runbook chunk to probe,
     bad settings; NOT a model failure

Usage: ``uv run python scripts/check_llm.py`` (settings come from the
SENTINEL_* environment exactly as production reads them).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SENTINEL_SERVICE_DIR = PROJECT_ROOT / "services" / "aiops-sentinel"
sys.path.insert(0, str(SENTINEL_SERVICE_DIR))

EXIT_HEALTHY = 0
EXIT_DEGENERATE = 1
EXIT_UNREACHABLE = 2
EXIT_ENVIRONMENT = 3

# The fixed synthetic incident: the pool-exhaustion evidence flavor the
# live runbook corpus documents (e2e_helpers.POOL_EXHAUSTION_DETAIL).
PROBE_SERVICE = "person-api"
PROBE_ENDPOINT = "/api/v1/active/workers/check-llm-probe"
PROBE_SIGNATURE = "Too many concurrent requests. Please try again shortly."


def _fail(code: int, msg: str) -> int:
    print(f"check_llm: FAIL ({msg})", file=sys.stderr)
    return code


def build_probe_messages(incident: object, chunk_row: tuple) -> list:
    """The exact production message shape (nodes._build_messages): the
    system prompt plus an incident/correlation/chunk JSON payload.

    Module-level and import-light on purpose: the shape-parity test
    (tests/test_check_llm_probe.py) calls it directly to pin the probe's
    payload against ``_build_messages`` output — prompt drift breaks a
    test, not a silent run against a stale shape (review m3).
    ``chunk_row`` is ``(chunk_id, doc_id, section, body)`` from
    ``rag_chunks``; ``body_excerpt`` is the retriever's first-240-chars
    contract.
    """
    from aiops_sentinel.graph.nodes import _SYSTEM_PROMPT

    _chunk_id, doc_id, section, body = chunk_row
    user_payload = {
        "incident": incident.model_dump(mode="json"),
        "correlation": {
            "window_events": 1,
            "distinct_error_signatures": 1,
            "distinct_services": 1,
            "related_incident_fps": [],
        },
        "retrieved_chunks": [
            {
                "chunk_id": _chunk_id,
                "doc_id": doc_id,
                "section": section,
                "body_excerpt": body[:240],
            }
        ],
    }
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload)},
    ]


async def _probe() -> int:
    # Settings first — a misconfigured environment is an environment error,
    # never reported as model failure.
    try:
        from aiops_sentinel.config import get_settings

        settings = get_settings()
    except Exception as exc:  # pydantic ValidationError, bad env values
        return _fail(EXIT_ENVIRONMENT, f"settings invalid: {exc}")

    db_path: Path = settings.STATE_DB_PATH
    if not db_path.exists():
        return _fail(
            EXIT_ENVIRONMENT,
            f"state DB not found at {db_path} — run scripts/launch_sentinel_ops.sh "
            "(it builds the RAG index at startup) or scripts/demo_reset.sh first",
        )

    # Import failures (a rename in the sentinel package, a moved module)
    # are ENVIRONMENT errors — never exit 1, which is reserved for "the
    # server answered with degenerate output" (review m1).
    try:
        import aiosqlite

        from aiops_sentinel.graph.state import (
            Citation,
            IncidentEvent,
            LLMRCAOutput,
        )
        from aiops_sentinel.llm.client import LLMUnavailable, QwenStructuredLLM
        from aiops_sentinel.rag.index import validate_citations
    except Exception as exc:
        return _fail(EXIT_ENVIRONMENT, f"cannot import sentinel modules: {exc}")

    # Read-only open: the probe must never mutate state.
    try:
        db = await aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception as exc:
        return _fail(EXIT_ENVIRONMENT, f"cannot open {db_path} read-only: {exc}")

    try:
        # One runbook chunk for the probe — no chunk means there is nothing
        # to cite, which is an environment error, not a model failure.
        async with db.execute(
            "SELECT chunk_id, doc_id, section, body FROM rag_chunks "
            "WHERE doc_id LIKE '%pool_exhaustion%' LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return _fail(
                EXIT_ENVIRONMENT,
                "no pool_exhaustion chunk in rag_chunks — the RAG index is "
                "missing or empty; rebuild it (reindex) before trusting any "
                "probe result",
            )
        chunk_id, doc_id, section, body = row

        incident = IncidentEvent(
            service=PROBE_SERVICE,
            endpoint=PROBE_ENDPOINT,
            error_signature=PROBE_SIGNATURE,
            timestamp=datetime.now(timezone.utc),
            trace_id="checkllmprob00000000000000000t1",
            request_id="checkllmprob00000000000000000r1",
            raw_log=(
                f"status=503 method=GET {PROBE_ENDPOINT} "
                f"error={PROBE_SIGNATURE!r}"
            ),
            fingerprint=hashlib.sha256(
                f"{PROBE_SERVICE}|{PROBE_SIGNATURE}|{PROBE_ENDPOINT}".encode()
            ).hexdigest()[:16],
        )

        messages = build_probe_messages(incident, row)

        # The real wrapper — in-band schema, extraction, placeholder guards,
        # repair retry — is the thing under test.
        try:
            out = await QwenStructuredLLM(settings).complete_structured(
                LLMRCAOutput, messages
            )
        except LLMUnavailable as exc:
            if exc.reason in ("llm_unavailable", "timeout"):
                return _fail(
                    EXIT_UNREACHABLE,
                    f"LLM server unreachable at {settings.QWEN_BASE_URL} "
                    f"(reason={exc.reason}) — start omlx / check the endpoint; "
                    "this is an outage, not degenerate output",
                )
            return _fail(
                EXIT_DEGENERATE,
                "degenerate output — the server answered but the boundary "
                f"rejected all {settings.LLM_REPAIR_RETRIES + 1} attempt(s) "
                f"(repair retries exhausted): {exc}",
            )

        # The real citation validator against the same read-only connection:
        # chunk citations verify iff the quote is a verbatim substring of
        # the indexed chunk body; drops halve confidence.
        citations = [
            Citation(kind="chunk", ref=c.ref, quote=c.quote)
            for c in out.evidence_citations
        ]
        result = await validate_citations(db, citations, out.confidence)
        verified = [c for c in result.citations if c.verified]

        if not verified:
            detail = f"dropped: {result.dropped}" if result.dropped else (
                "model cited no chunks at all"
            )
            return _fail(
                EXIT_DEGENERATE,
                f"no verified chunk citation survived validation ({detail}) — "
                f"proposed action was {out.dry_run_action!r}",
            )

        print("check_llm: PASS — output boundary healthy")
        print(f"  model:          {settings.QWEN_MODEL}")
        print(f"  endpoint:       {settings.QWEN_BASE_URL}")
        print(f"  runbook chunk:  {chunk_id} ({doc_id} / {section})")
        print(f"  root_cause:     {out.root_cause[:160]}")
        # Report BOTH the model's raw confidence and the post-validation
        # value the policy gate actually sees (drops halve it — review m2).
        # Printing only the raw number disagreed with the approval row
        # whenever a citation was dropped.
        print(
            f"  action:         {out.dry_run_action} "
            f"(confidence {out.confidence} raw -> {result.confidence} post-validation)"
        )
        for c in verified:
            print(f"  verified quote: {c.ref} — {c.quote[:120]!r}")
        if result.dropped:
            print(f"  dropped:        {result.dropped}")
        return EXIT_HEALTHY
    finally:
        await db.close()


def main() -> None:
    try:
        sys.exit(asyncio.run(_probe()))
    except SystemExit:
        raise
    except Exception as exc:
        # Anything unhandled (a code bug, an unexpected crash) is an
        # ENVIRONMENT error, never exit 1 — that code means "the server
        # answered with degenerate output" and sending the operator to a
        # boundary-failure hunt for a probe bug would be wrong (review m1).
        print(
            f"check_llm: FAIL (probe crashed — environment/code error: {exc!r})",
            file=sys.stderr,
        )
        sys.exit(EXIT_ENVIRONMENT)


if __name__ == "__main__":
    main()