"""Shape-parity pin for scripts/check_llm.py (review m3).

The probe rebuilds the production message shape by hand — it imports
``nodes._SYSTEM_PROMPT`` and serializes its own incident/correlation/chunk
payload. If the production prompt assembly (``nodes._build_messages``)
evolves — new fields, reordering, a different excerpt contract — the probe
would silently test the STALE shape while production moves on. This test
pins the two together: prompt drift breaks a test, not a silent run.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = SERVICE_DIR.parents[1]
PROBE_SCRIPT = PROJECT_ROOT / "scripts" / "check_llm.py"


@pytest.fixture(scope="module")
def probe_module():
    """Load scripts/check_llm.py by path — it is a script, not an installed
    package. Loading it has no side effects beyond a sys.path insert."""
    spec = importlib.util.spec_from_file_location(
        "check_llm_probe_under_test", PROBE_SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _incident():
    from aiops_sentinel.graph.state import IncidentEvent

    return IncidentEvent(
        service="person-api",
        endpoint="/api/v1/active/workers/check-llm-probe",
        error_signature="Too many concurrent requests. Please try again shortly.",
        timestamp=datetime(2026, 12, 25, 22, 0, 0, tzinfo=timezone.utc),
        trace_id="paritytrace000000000000000001",
        request_id="parityreqid00000000000000001",
        raw_log="status=503 method=GET /api/v1/active/workers/check-llm-probe",
        fingerprint="parityfingerprint1",
    )


def test_probe_messages_match_production_build_messages(probe_module):
    """The probe's message list must be BYTE-IDENTICAL to what production
    builds for the same incident/correlation/chunk data — including the
    240-char body_excerpt contract and the correlation payload keys."""
    from aiops_sentinel.graph.nodes import _build_messages
    from aiops_sentinel.graph.state import (
        Correlation,
        GraphState,
        RetrievedChunk,
    )

    incident = _incident()
    body = "runbook body text " * 40  # well over the 240-char excerpt cap
    chunk_row = ("chunk-parity-1", "doc-pool-exhaustion", "Pool exhaustion", body)

    probe_messages = probe_module.build_probe_messages(incident, chunk_row)

    state = GraphState(
        thread_id="parity-thread",
        incident=incident,
        correlation=Correlation(
            window_events=1,
            distinct_error_signatures=1,
            distinct_services=1,
        ),
        retrieved_chunks=[
            RetrievedChunk(
                chunk_id=chunk_row[0],
                doc_id=chunk_row[1],
                section=chunk_row[2],
                body_excerpt=body[:240],
                score=1.0,
                source_kind="runbook",
            )
        ],
    )
    production_messages = _build_messages(state)

    assert probe_messages == production_messages


def test_probe_system_prompt_is_the_production_prompt(probe_module):
    """Explicit, separate from the list-equality test above: the probe must
    carry nodes._SYSTEM_PROMPT verbatim (a probe-local prompt would test a
    different contract than the one the graph runs)."""
    from aiops_sentinel.graph.nodes import _SYSTEM_PROMPT

    incident = _incident()
    messages = probe_module.build_probe_messages(
        incident, ("c", "d", "s", "body text")
    )
    assert messages[0] == {"role": "system", "content": _SYSTEM_PROMPT}
    assert messages[1]["role"] == "user"