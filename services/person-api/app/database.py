from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

# H3: statement_timeout engine-wide so EVERY real query is bounded by
# DB_QUERY_TIMEOUT, not just /test/db-delay. DB_QUERY_TIMEOUT is seconds;
# asyncpg/PostgreSQL take milliseconds, hence the int(x * 1000) conversion
# (a bare "1.0" would be read as 1ms and time out every query).
# server_settings is a PostgreSQL-only connect arg — skip it on SQLite
# (the hermetic test engine) where it would be rejected.
_connect_args: dict = {}
if settings.DATABASE_URL.startswith("postgresql"):
    _connect_args["server_settings"] = {
        "statement_timeout": str(int(settings.DB_QUERY_TIMEOUT * 1000)),
    }

engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=settings.MAX_CONCURRENT,
    max_overflow=5,
    pool_recycle=3600,
    pool_pre_ping=True,
    connect_args=_connect_args,
)

async_session_factory = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()