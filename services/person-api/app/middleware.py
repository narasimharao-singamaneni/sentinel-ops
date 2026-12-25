import asyncio
import logging

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import settings
from app.core.logging import setup_logger

logger = setup_logger()
_semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT)

SKIP_PATHS = (
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/favicon.ico",
    "/api/v1/telemetry/pool",
    "/api/v1/telemetry/cache",
)


class ConcurrencyLimiterMiddleware:
    """Raw ASGI middleware — avoids BaseHTTPMiddleware cancel scope issues.

    Starlette 0.30+'s BaseHTTPMiddleware.call_next() creates a CollapsingCancelScope
    that can crash with 'exit cancel scope in different task' when concurrent requests
    timeout. This raw implementation avoids that entirely.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)

        if request.url.path in SKIP_PATHS:
            await self.app(scope, receive, send)
            return

        # Capture the semaphore ONCE per request: reset_pool swaps the module
        # global mid-request, and a release that re-read the global would
        # release the NEW semaphore (inflating it past MAX_CONCURRENT and
        # skewing telemetry). Acquire/release must name the same object.
        semaphore = _semaphore
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=settings.SEMAPHORE_TIMEOUT)
        except asyncio.TimeoutError:
            response = JSONResponse(
                status_code=503,
                content={"detail": "Too many concurrent requests. Please try again shortly."},
            )
            await response(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        finally:
            semaphore.release()


def reset_semaphore() -> None:
    """Reset the semaphore to its initial state. For test isolation."""
    global _semaphore
    _semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT)


def concurrency_in_use() -> int:
    """Slots currently held by in-flight requests.

    The semaphore starts at MAX_CONCURRENT and decrements per acquire, so
    in-use is the deficit. The accessor OWNS the computation and the
    private reach (D12 — no cross-module private access): callers never
    touch ``_semaphore`` themselves. It reads the module global at CALL
    time — ``reset_semaphore`` swaps it, and the next read sees the new
    object (test isolation holds).
    """
    return max(0, settings.MAX_CONCURRENT - _semaphore._value)