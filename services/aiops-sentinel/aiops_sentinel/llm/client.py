"""complete_structured — the only path to the LLM (D7).

One wrapper mediates every LLM call. Unconstrained chat completion +
first-complete-JSON-object extraction (:func:`_extract_json`) + Pydantic
validation of the extracted text as the SOLE structural guarantee +
exactly one repair retry (``SENTINEL_LLM_REPAIR_RETRIES``). Any failure at
any layer raises :class:`LLMUnavailable` — the wrapper's only exception —
which every node maps to its documented fail-closed fallback.

The protocol-level structured-output guarantee (``response_format``
json_schema strict) is WITHDRAWN: the reference serving engine (omlx)
degenerates under constrained decoding on real-size prompts — string fields
come back as ``"..."`` placeholders, or the input payload is echoed back
(2026-12-25 live RCA failures; five-variant replay evidence in
``tmp/repro_llm2.py``, OpenSpec change ``llm-output-boundary``). Withdrawal
ONLY works paired with in-band schema delivery (:func:`_schema_instruction`):
without the constraint, nothing else tells the model the expected shape, and
a captured first attempt came back as a coherent-but-wrong schema (the
incident echoed back) — every call repair-dependent. Do not re-add
``response_format`` or drop the schema message without re-running the
variant matrix (``tmp/repro_llm2.py``) and the two live e2e tests.

Never-5xx becomes structural here: v1's H2 (``choices[0]`` IndexError) and
M9 (greedy regex spanning multiple JSON blocks) are both eradicated because
this module is the ONLY code that touches the HTTP response, and it catches
the full exception surface. ``_extract_json`` is non-greedy by construction
(``raw_decode`` takes the first COMPLETE object), so M9 cannot return
through the parse path either.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Literal, Protocol, TypedDict, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from aiops_sentinel.config import Settings, get_settings

log = logging.getLogger("aiops_sentinel.llm")

ModelT = TypeVar("ModelT", bound=BaseModel)


class Message(TypedDict):
    """OpenAI-style chat message."""

    role: Literal["system", "user", "assistant"]
    content: str


class LLMUnavailable(Exception):
    """The wrapper's only exception. reason feeds RCAResult.fallback_reason."""

    def __init__(self, reason: Literal["llm_unavailable", "timeout", "validation_failed"]) -> None:
        self.reason = reason
        super().__init__(reason)


def _extract_json(text: str) -> str:
    """The first COMPLETE, valid JSON object in assistant content.

    Presentation is not contract: markdown fences are stripped, then the
    text is scanned from the first ``{`` and ``raw_decode`` takes the first
    object that decodes whole — nesting and strings inside are the
    decoder's problem, never a regex's. On failure the scan advances to the
    next ``{`` (a brace in prose before the real object is skipped, and a
    truncated leading object is not mistaken for the answer). When nothing
    complete decodes, ``JSONDecodeError`` is raised — which lands in
    complete_structured's existing catch, so extraction failure flows
    through the repair retry and ``LLMUnavailable("validation_failed")``
    like any other invalid output.

    Explicitly NOT v1's greedy ``re.search(r"\\{.*\\}")`` — that regex was
    v1's documented M9 bug (it spans multiple JSON blocks into one
    unparseable mess). ``raw_decode`` is non-greedy by construction.
    """
    cleaned = re.sub(r"```[^\n]*\n?", "", text)  # ```json fences and bare ```
    decoder = json.JSONDecoder()
    i = cleaned.find("{")
    while i != -1:
        try:
            _, end = decoder.raw_decode(cleaned, i)
            return cleaned[i:end]
        except json.JSONDecodeError:
            i = cleaned.find("{", i + 1)
    raise json.JSONDecodeError("no complete JSON object in LLM content", text, 0)


def _schema_instruction(schema: type[BaseModel]) -> str:
    """The in-band schema delivery (llm-output-boundary D5).

    With ``response_format`` withdrawn, the protocol no longer tells the
    model the expected shape — apply-phase capture proved the first
    attempt then comes back as a coherent-but-wrong schema (the incident
    echoed back), making 100% of calls repair-dependent. The serialized
    JSON Schema rides in a prepended system message instead: the graph
    nodes, the CLI, and the probe all get correct shape delivery from the
    one mediation point, and ``_SYSTEM_PROMPT``'s "matches the provided
    schema exactly" becomes literally true.
    """
    return (
        "Respond with a single JSON object that matches this JSON Schema "
        "exactly. Output only the JSON object — no prose, no code fences.\n"
        + json.dumps(schema.model_json_schema(), ensure_ascii=False)
    )


class StructuredLLM(Protocol):
    """The injection seam: nodes depend on this protocol, not the concrete client."""

    async def complete_structured(
        self,
        schema: type[ModelT],
        messages: list[Message],
        temperature: float = 0.0,
    ) -> ModelT: ...


class QwenStructuredLLM:
    """Sole LLM entry point against an OpenAI-compatible server (omlx).

    Raises LLMUnavailable on any failure — never transport/parse/index errors
    to callers. temperature=0 default is deliberate: greedy decoding makes
    RCA text byte-stable for openwindow's dedupe window (v1 rationale kept).
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def complete_structured(
        self,
        schema: type[ModelT],
        messages: list[Message],
        temperature: float = 0.0,
    ) -> ModelT:
        settings = self._settings
        url = f"{settings.QWEN_BASE_URL.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {settings.QWEN_API_KEY}"}
        # No response_format: the protocol-level constrained-decoding
        # guarantee is withdrawn (module docstring — omlx degenerates on
        # real-size prompts). Pydantic validation of the extracted JSON is
        # the sole structural guarantee.
        payload_base = {
            "model": settings.QWEN_MODEL,
            "temperature": temperature,
        }

        attempts = 1 + max(0, settings.LLM_REPAIR_RETRIES)
        # In-band schema delivery (D5): the schema message leads the
        # conversation and rides through the repair retry at position
        # zero — the caller's messages are never mutated.
        conversation: list[Message] = [
            {"role": "system", "content": _schema_instruction(schema)},
            *messages,
        ]
        last_error: str = ""

        for attempt in range(attempts):
            content = await self._call(url, headers, {**payload_base, "messages": conversation})
            try:
                return schema.model_validate_json(_extract_json(content))
            except (ValidationError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                if attempt + 1 < attempts:
                    # Exactly one repair retry (D7): feed the validation
                    # errors back and ask for the schema shape again.
                    conversation = [
                        *conversation,
                        {"role": "assistant", "content": content},
                        {
                            "role": "user",
                            "content": (
                                f"Previous output failed validation: {last_error}. "
                                "Respond with JSON matching the schema exactly."
                            ),
                        },
                    ]
                    continue
        # Exhausted (review M2): the failure detail used to die with
        # ``last_error`` — ``fallback_reason: validation_failed`` alone told
        # an operator nothing about WHAT the model returned (diagnosing the
        # 2026-12-25 e2e degeneracy required a hand-built logging proxy).
        # Log the attempt count, the validation error, and a truncated
        # content excerpt so the next 3 AM incident is a grep, not an
        # archaeology project.
        log.warning(
            "LLM output rejected after %d attempt(s) — last_error: %s | "
            "content excerpt: %r",
            attempts,
            last_error,
            content[:500],
        )
        raise LLMUnavailable("validation_failed")

    async def _call(
        self, url: str, headers: dict[str, str], payload: dict
    ) -> str:
        """One HTTP attempt -> the assistant content string.

        The ONLY place an LLM HTTP response is touched. Every failure mode
        maps to LLMUnavailable with the design's reason.
        """
        timeout = self._settings.LLM_TIMEOUT_SECONDS
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                data = response.json()
        except (httpx.TimeoutException, asyncio.TimeoutError):
            # Review m4: the transport family was wholly unlogged — `from
            # None` suppressed the chain and the operator got a bare
            # "timeout" with no endpoint or duration. Log, THEN drop.
            log.warning("LLM request timed out after %ss — %s", timeout, url)
            raise LLMUnavailable("timeout") from None
        except (httpx.HTTPError, OSError, ValueError) as exc:
            # ConnectError, HTTPStatusError, malformed JSON body, socket errors.
            # Review m4: name the failure class AND the endpoint — the httpx
            # message itself ("All connection attempts failed") carries
            # neither, and connect-refused / HTTP 500 / malformed body were
            # all indistinguishable "llm_unavailable" before.
            log.warning(
                "LLM request failed — %s: %s — %s", type(exc).__name__, exc, url
            )
            raise LLMUnavailable("llm_unavailable") from None

        # H2 guard: empty choices must never IndexError. v5 (task 4.2,
        # M6): element types are validated BEFORE field access — a
        # ``choices`` that is not a list, a choices element that is not a
        # dict, or a ``message`` that is not a dict all map to
        # LLMUnavailable, never AttributeError/IndexError: the module's
        # "never transport/parse/index errors to callers" docstring becomes
        # structurally true. Review m4: each guard logs which one fired, so
        # the shape failure is greppable, not inferred.
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            log.warning(
                "LLM response shape: choices missing/empty/not a list — %r",
                str(choices)[:200],
            )
            raise LLMUnavailable("llm_unavailable")
        choice = choices[0]
        if not isinstance(choice, dict):
            log.warning(
                "LLM response shape: choices[0] is not an object — %r",
                str(choice)[:200],
            )
            raise LLMUnavailable("llm_unavailable")
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            log.warning(
                "LLM response shape: message is not an object — %r",
                str(message)[:200],
            )
            raise LLMUnavailable("llm_unavailable")
        content = message.get("content") or ""
        if not content.strip():
            log.warning(
                "LLM response shape: empty assistant content (message keys: %s)",
                sorted(message),
            )
            raise LLMUnavailable("llm_unavailable")
        return content
