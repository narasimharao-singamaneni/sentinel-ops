"""Fault-injection routes (M3).

The /test/* endpoints exist only to drive chaos and certification harnesses.
They are mounted exclusively through create_test_router(), which returns
None outside test mode — the production route table carries no
fault-injection endpoints. The gate is the single is_test_mode() switch
(app.otel.is_test_mode), shared with get_test_exporter().
"""

import asyncio

from fastapi import APIRouter
from starlette.responses import JSONResponse

from app.config import settings
from app.database import async_session_factory, engine
from app.otel import is_test_mode


def create_test_router() -> APIRouter | None:
    """Build the /test/* router, or None when test mode is off (M3 gate)."""
    if not is_test_mode():
        return None

    router = APIRouter(include_in_schema=False)

    @router.get("/test/delay")
    async def test_delay(delay: float = 0.2):
        await asyncio.sleep(delay)
        return {"delayed": True}

    @router.get("/test/db-delay")
    async def test_db_delay(delay: float = 0.2):
        """Execute a real PostgreSQL pg_sleep(N) through the normal session.

        PostgreSQL only. delay <= DB_QUERY_TIMEOUT -> 200, otherwise 504.
        On 504 the DB session/connection and any request state are released.

        Two cancellation paths converge on the same 504: the explicit
        asyncio.wait_for guard below, and the engine-wide statement_timeout
        (H3) which makes PostgreSQL itself cancel the query server-side
        (asyncpg QueryCanceledError). Both are treated as query timeouts.
        """
        if engine.dialect.name != "postgresql":
            return JSONResponse(
                status_code=503,
                content={"detail": "engine unsupported: /test/db-delay requires PostgreSQL"},
            )

        from sqlalchemy import text

        session = async_session_factory()
        try:
            try:
                await asyncio.wait_for(
                    session.execute(text(f"SELECT pg_sleep({float(delay)})")),
                    timeout=settings.DB_QUERY_TIMEOUT,
                )
            except asyncio.TimeoutError:
                await session.close()
                return _db_timeout_response(float(delay))
            except Exception as exc:  # server-side statement_timeout cancel (H3)
                if _is_query_canceled(exc):
                    await session.close()
                    return _db_timeout_response(float(delay))
                raise
            return {"delayed": True, "db_delay": True, "delay": float(delay)}
        finally:
            await session.close()

    return router


def _is_query_canceled(exc: BaseException) -> bool:
    """True when exc (possibly wrapped by SQLAlchemy) is a PostgreSQL
    query cancellation — SQLSTATE 57014 (query_canceled), raised by the
    engine-wide statement_timeout."""
    try:
        from asyncpg.exceptions import QueryCanceledError
    except ImportError:  # pragma: no cover - asyncpg is a hard dependency
        return False
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, QueryCanceledError):
            return True
        exc = exc.__cause__ or exc.__context__


def _db_timeout_response(delay: float) -> JSONResponse:
    return JSONResponse(
        status_code=504,
        content={
            "detail": (
                f"database query timeout after {settings.DB_QUERY_TIMEOUT}s "
                f"(pg_sleep {delay}s exceeded DB_QUERY_TIMEOUT)"
            )
        },
    )