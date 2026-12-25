"""complete_structured — the only path to the LLM (D7).

One wrapper mediates every LLM call. Protocol-level structured output
(``response_format`` json_schema strict) + Pydantic validation as a second
layer + exactly one repair retry (``SENTINEL_LLM_REPAIR_RETRIES``). Any
failure at any layer raises :class:`LLMUnavailable` — the wrapper's only
exception — which every node maps to its documented fallback.

Never-5xx becomes structural here: v1's H2 (``choices[0]`` IndexError) and
M9 (greedy regex spanning multiple JSON blocks) are both eradicated because
this module is the ONLY code that touches the HTTP response, and it catches
the full exception surface.
"""

from __future__ import annotations

import asyncio
import json
from typing import Literal, Protocol, TypedDict, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from aiops_sentinel.config import Settings, get_settings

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
        payload_base = {
            "model": settings.QWEN_MODEL,
            "temperature": temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": schema.model_json_schema(),
                },
            },
        }

        attempts = 1 + max(0, settings.LLM_REPAIR_RETRIES)
        conversation: list[Message] = list(messages)
        last_error: str = ""

        for attempt in range(attempts):
            content = await self._call(url, headers, {**payload_base, "messages": conversation})
            try:
                return schema.model_validate_json(content)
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
            raise LLMUnavailable("timeout") from None
        except (httpx.HTTPError, OSError, ValueError):
            # ConnectError, HTTPStatusError, malformed JSON body, socket errors.
            raise LLMUnavailable("llm_unavailable") from None

        # H2 guard: empty choices must never IndexError. v5 (task 4.2,
        # M6): element types are validated BEFORE field access — a
        # ``choices`` that is not a list, a choices element that is not a
        # dict, or a ``message`` that is not a dict all map to
        # LLMUnavailable, never AttributeError/IndexError: the module's
        # "never transport/parse/index errors to callers" docstring becomes
        # structurally true.
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise LLMUnavailable("llm_unavailable")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise LLMUnavailable("llm_unavailable")
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            raise LLMUnavailable("llm_unavailable")
        content = message.get("content") or ""
        if not content.strip():
            raise LLMUnavailable("llm_unavailable")
        return content
