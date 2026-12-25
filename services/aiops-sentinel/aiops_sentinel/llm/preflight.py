"""Startup model preflight (D1).

Validates the configured ``QWEN_MODEL`` against the live server's
``/v1/models`` before anything else touches the LLM. The v1 H1 disease
(model-pin drift degrading every RCA to fallback silently) is hard-fail
here, never silent.
"""

from __future__ import annotations

import httpx

from aiops_sentinel.config import Settings


class ModelNotServed(Exception):
    """Startup/settings failure: the configured model is not served, or the
    LLM server cannot be reached at all. CLI exit code 1."""


async def check_model_served(settings: Settings) -> None:
    """Raise ModelNotServed if QWEN_MODEL is not in /v1/models.

    Error message lists configured model + served ids + the swap hint
    (omlx holds one model resident at a time — the operator swaps on the
    LLM host; sentinel never auto-swaps).
    """
    url = f"{settings.QWEN_BASE_URL.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {settings.QWEN_API_KEY}"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()
    except (httpx.TimeoutException,) as exc:
        raise ModelNotServed(
            f"LLM server timed out at {url} — is omlx running?"
        ) from exc
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise ModelNotServed(
            f"LLM server unreachable at {url} — is omlx running on :8000?"
        ) from exc

    served = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict)]
    if settings.QWEN_MODEL not in served:
        raise ModelNotServed(
            f"configured model {settings.QWEN_MODEL!r} is not served. "
            f"Served ids: {served or '(none)'} — swap with "
            f"SENTINEL_QWEN_MODEL=<served id>; omlx holds one model "
            "resident at a time, so swap on the LLM host first."
        )
