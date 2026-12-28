"""The LLM wrapper boundary (OpenSpec change llm-output-boundary).

Two surfaces, one contract:

1. ``_extract_json`` — the pure extraction step between the HTTP response
   and Pydantic validation: fences stripped, first COMPLETE JSON object
   via ``raw_decode`` (never v1's greedy M9 regex), JSONDecodeError when
   nothing complete decodes.
2. ``QwenStructuredLLM.complete_structured`` — the wrapper itself, driven
   against a REAL loopback server with scripted assistant contents (D12
   discipline: the double is a constructor-argument server, no
   ``unittest.mock``, no mock transport). The request payload is captured
   server-side, so "no ``response_format``" is an observed fact, not an
   assumption.

Failure contract pins: extraction/parse failure flows through the existing
repair retry (``LLM_REPAIR_RETRIES``), exhausted -> ``LLMUnavailable
("validation_failed")`` — fail-closed, never a 5xx-shaped escape.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket

import pytest
import pytest_asyncio
from pydantic import ValidationError

from aiops_sentinel.graph.state import LLMRCAOutput
from aiops_sentinel.llm.client import (
    LLMUnavailable,
    QwenStructuredLLM,
    _extract_json,
)

# A valid RCA the scripted server can emit (fenced or bare).
VALID_RCA = {
    "root_cause": "pool exhaustion in person-api",
    "confidence": 0.72,
    "evidence_citations": [{"ref": "c1", "quote": "Too many concurrent requests"}],
    "dry_run_action": "reset_pool",
    "reasoning": "503 wall matches the runbook signature",
}


# ---------------------------------------------------------------------------
# _extract_json — pure function, no server
# ---------------------------------------------------------------------------


def test_extract_json_fenced():
    text = f"```json\n{json.dumps(VALID_RCA)}\n```"
    assert json.loads(_extract_json(text)) == VALID_RCA


def test_extract_json_bare_fence():
    text = f"```\n{json.dumps(VALID_RCA)}\n```"
    assert json.loads(_extract_json(text)) == VALID_RCA


def test_extract_json_bare():
    text = json.dumps(VALID_RCA)
    assert json.loads(_extract_json(text)) == VALID_RCA


def test_extract_json_prose_wrapped():
    text = (
        "Sure! Here is my analysis:\n"
        f"```json\n{json.dumps(VALID_RCA)}\n```\n"
        "Hope that helps."
    )
    assert json.loads(_extract_json(text)) == VALID_RCA


def test_extract_json_brace_in_prose_before_the_real_object():
    real = {"root_cause": "x"}
    text = f"note {{not json}} then {json.dumps(real)}"
    assert json.loads(_extract_json(text)) == real


def test_extract_json_first_complete_object_wins():
    """Multiple JSON blocks: the FIRST complete object — never a greedy
    span joining two blocks (v1's M9), never the second one."""
    first = {"root_cause": "first"}
    second = {"root_cause": "second"}
    text = f"{json.dumps(first)}\n\nand later {json.dumps(second)}"
    assert json.loads(_extract_json(text)) == first


def test_extract_json_nested_braces_and_strings():
    real = {"root_cause": 'quote with { braces } and "quotes"'}
    assert json.loads(_extract_json(json.dumps(real))) == real


def test_extract_json_truncated_raises():
    with pytest.raises(json.JSONDecodeError):
        _extract_json('{"root_cause": "x", "confidence":')


def test_extract_json_garbage_no_braces_raises():
    with pytest.raises(json.JSONDecodeError):
        _extract_json("I cannot analyze this incident.")


def test_extract_json_braces_only_raises():
    with pytest.raises(json.JSONDecodeError):
        _extract_json("just { braces } no object")


# ---------------------------------------------------------------------------
# QwenStructuredLLM against a real loopback server with scripted contents
# ---------------------------------------------------------------------------


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _ScriptedLLMServer:
    """Answers the wrapper's POSTs with queued assistant contents and
    captures every request payload server-side. ``raw`` queues bypass the
    envelope builder entirely — malformed-shape responses (review m4's
    logging pins) are scripted as exact bytes, still server-side, still no
    mock transport."""

    def __init__(self) -> None:
        self.contents: list[str] = []
        self.raw: list[bytes] = []
        self.payloads: list[dict] = []
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            body = await reader.readexactly(length) if length else b"{}"
            self.payloads.append(json.loads(body))
            if self.raw:
                envelope = self.raw.pop(0)
            else:
                content = self.contents.pop(0) if self.contents else ""
                envelope = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": content}}]}
                ).encode()
            head_out = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(envelope)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n"
            )
            writer.write(head_out + envelope)
            await writer.drain()
        except (OSError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


@pytest_asyncio.fixture
async def server():
    srv = _ScriptedLLMServer()
    await srv.start()
    yield srv
    await srv.stop()


def _wrapper(settings, port: int) -> QwenStructuredLLM:
    return QwenStructuredLLM(
        settings.model_copy(
            update={
                "QWEN_BASE_URL": f"http://127.0.0.1:{port}",
                "LLM_REPAIR_RETRIES": 1,  # exactly one repair retry, pinned
            }
        )
    )


MESSAGES = [
    {"role": "system", "content": "you are an RCA engine"},
    {"role": "user", "content": "analyze this incident"},
]


async def test_payload_carries_no_response_format(server, settings):
    """The withdrawn guarantee, observed server-side: the request payload
    must NOT carry response_format — plain chat completion only. The
    caller's messages follow the in-band schema message unchanged (D5)."""
    server.contents = [json.dumps(VALID_RCA)]
    out = await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    assert out.root_cause == VALID_RCA["root_cause"]
    payload = server.payloads[0]
    assert "response_format" not in payload
    assert payload["model"] and payload["temperature"] == 0.0
    assert payload["messages"][1:] == MESSAGES


async def test_schema_delivered_in_band(server, settings):
    """D5: the first system message carries the serialized JSON Schema —
    without the protocol constraint it is the ONLY shape information the
    model receives. Required fields and the whitelist enum must appear."""
    server.contents = [json.dumps(VALID_RCA)]
    await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    messages = server.payloads[0]["messages"]
    assert messages[0]["role"] == "system"
    content = messages[0]["content"]
    for field in ("root_cause", "confidence", "dry_run_action", "reasoning"):
        assert field in content, f"schema message missing {field!r}"
    assert "flush_cache" in content and "reset_pool" in content
    # The instruction pins presentation: JSON only, no fences.
    assert "JSON object" in content


async def test_schema_rides_through_the_repair_retry(server, settings):
    """The schema message leads the conversation at position zero and
    survives into the repair conversation — retries never re-learn the
    shape from the pydantic error text."""
    server.contents = ["nope", json.dumps(VALID_RCA)]
    await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    repair_conv = server.payloads[1]["messages"]
    assert repair_conv[0] == server.payloads[0]["messages"][0]
    # The first conversation survives verbatim as a prefix; the repair
    # turns append after it.
    first_conv = server.payloads[0]["messages"]
    assert repair_conv[: len(first_conv)] == first_conv
    assert len(repair_conv) == len(first_conv) + 2


async def test_fenced_rca_parses_end_to_end(server, settings):
    server.contents = [f"```json\n{json.dumps(VALID_RCA)}\n```"]
    out = await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    assert out.dry_run_action == "reset_pool"
    assert out.confidence == 0.72
    assert len(server.payloads) == 1


async def test_garbage_then_valid_repair_retry_succeeds(server, settings):
    """Extraction failure rides the EXISTING repair-retry path: the error
    is fed back, the second answer parses, one call total becomes two."""
    server.contents = ["I cannot analyze this.", json.dumps(VALID_RCA)]
    out = await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    assert out.root_cause == VALID_RCA["root_cause"]
    assert len(server.payloads) == 2
    repair_conv = server.payloads[1]["messages"]
    # The failed content rides back as an assistant turn + the repair ask.
    assert repair_conv[-2] == {
        "role": "assistant",
        "content": "I cannot analyze this.",
    }
    assert "failed validation" in repair_conv[-1]["content"]


async def test_garbage_then_garbage_raises_validation_failed(server, settings, caplog):
    """Exhausted retries -> the wrapper's single exception, fail-closed.
    Review M2: the rejection detail is LOGGED before the raise — attempt
    count, last validation error, and a content excerpt — so the next 3 AM
    incident is a grep, not proxy-building archaeology."""
    server.contents = ["nope", "still nope"]
    with caplog.at_level(logging.WARNING, logger="aiops_sentinel.llm"):
        with pytest.raises(LLMUnavailable) as excinfo:
            await _wrapper(settings, server.port).complete_structured(
                LLMRCAOutput, MESSAGES
            )
    assert excinfo.value.reason == "validation_failed"
    assert len(server.payloads) == 2  # exactly one repair retry
    warnings = [r for r in caplog.records if r.name == "aiops_sentinel.llm"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "2 attempt" in msg  # attempt count
    assert "still nope" in msg  # the last rejected content rides in the excerpt


async def test_degenerate_placeholder_triggers_the_repair_retry(server, settings):
    """The observed omlx failure signature — root_cause/reasoning as "..."
    — is rejected by the LLMRCAOutput validators, so the repair retry
    fires and the degenerate answer can never ride through (task 2.1's
    end-to-end: the guard needs zero client plumbing)."""
    degenerate = json.dumps(
        {
            "root_cause": "...",
            "confidence": 0.45,
            "evidence_citations": [{"ref": "c1", "quote": "..."}],
            "dry_run_action": "manual_review",
            "reasoning": "...",
        }
    )
    server.contents = [degenerate, json.dumps(VALID_RCA)]
    out = await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    assert out.root_cause == VALID_RCA["root_cause"]
    assert len(server.payloads) == 2


async def test_truncated_json_triggers_the_repair_retry(server, settings):
    server.contents = ['{"root_cause": "x", "confidence":', json.dumps(VALID_RCA)]
    out = await _wrapper(settings, server.port).complete_structured(
        LLMRCAOutput, MESSAGES
    )
    assert out.root_cause == VALID_RCA["root_cause"]
    assert len(server.payloads) == 2


async def test_connect_refused_maps_to_llm_unavailable(settings, caplog):
    """Unreachable server is the wrapper's OTHER failure family — never a
    validation_failed masquerade (the probe's exit 1 vs 2 distinction).
    Review m4: the transport family is logged — connect-refused, HTTP 500,
    and a malformed body were indistinguishable "llm_unavailable" before."""
    llm = QwenStructuredLLM(
        settings.model_copy(
            update={"QWEN_BASE_URL": f"http://127.0.0.1:{_closed_port()}"}
        )
    )
    with caplog.at_level(logging.WARNING, logger="aiops_sentinel.llm"):
        with pytest.raises(LLMUnavailable) as excinfo:
            await llm.complete_structured(LLMRCAOutput, MESSAGES)
    assert excinfo.value.reason == "llm_unavailable"
    warnings = [r for r in caplog.records if r.name == "aiops_sentinel.llm"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "ConnectError" in msg  # the failure class is named
    assert "127.0.0.1" in msg  # and the endpoint it hit


@pytest.mark.parametrize(
    "envelope,expected_log",
    [
        (b'{"choices": []}', "choices missing/empty"),
        (b'{"choices": "oops"}', "choices missing/empty"),
        (b'{"choices": ["oops"]}', "choices[0] is not an object"),
        (b'{"choices": [{"message": "oops"}]}', "message is not an object"),
        (
            b'{"choices": [{"message": {"content": "   "}}]}',
            "empty assistant content",
        ),
    ],
)
async def test_shape_guards_log_which_check_fired(server, settings, caplog, envelope, expected_log):
    """Review m4: every shape guard in _call logs which one fired before
    raising — the 3 AM operator sees WHICH guard rejected the response,
    not just the reason string. Each still maps to llm_unavailable, never
    AttributeError/IndexError (the H2/M6 contract is unchanged)."""
    server.raw = [envelope]
    with caplog.at_level(logging.WARNING, logger="aiops_sentinel.llm"):
        with pytest.raises(LLMUnavailable) as excinfo:
            await _wrapper(settings, server.port).complete_structured(
                LLMRCAOutput, MESSAGES
            )
    assert excinfo.value.reason == "llm_unavailable"
    assert len(server.payloads) == 1  # shape failure is NOT a validation retry
    warnings = [r for r in caplog.records if r.name == "aiops_sentinel.llm"]
    assert len(warnings) == 1
    assert expected_log in warnings[0].getMessage()
