"""M2 (sentinel-ops-v10): cache-invalidation ordering + freshness contract.

Two locks on the read-cache lifecycle (design D2):

1. ORDERING (the regression proof): a recording double injected through
   ``create_worker_router(cache_ops=...)`` — constructor injection only,
   zero-mock rule — whose ``invalidate_worker`` hook reads the worker row
   through an INDEPENDENT session. It must see the NEW name: the commit
   must precede invalidation. Against the pre-fix ordering (invalidate
   before the handler's commit) the hook's read lands on the pre-mutation
   row — an uncommitted write is invisible to a separate connection under
   SQLite's journal and Postgres READ COMMITTED — so the test fails
   pre-fix and passes post-fix, deterministically on both engines.

2. FRESHNESS (the spec scenarios): on the normal ``cache_enabled=True``
   app, update->read returns the updated state and delete->read returns
   404. These pass pre-fix by construction; the ordering test above is
   the regression proof.
"""

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.database import get_session
from app.models import Worker
from app.workers import create_worker_router


class RecordingCacheOps:
    """Double for the read-cache ops, injected via constructor argument.

    ``invalidate_worker`` records the key, then reads the row through an
    independent session — exactly what a concurrent reader would see at
    invalidation time: committed data only. Sees the post-mutation value
    -> commit preceded invalidation (fixed); sees the pre-mutation value
    -> invalidation raced the uncommitted write (bug).
    """

    def __init__(self, session_factory):
        self._factory = session_factory
        self.invalidated: list[str] = []
        self.visible_names: dict[str, str | None] = {}

    async def get_worker(self, cache_key: str):
        return None  # force the DB read path on every GET

    async def set_worker(self, cache_key: str, data: dict, ttl: int) -> None:
        pass

    def record_cache_hit(self) -> None:
        pass

    def record_cache_miss(self) -> None:
        pass

    async def invalidate_worker(self, cache_key: str) -> None:
        self.invalidated.append(cache_key)
        worker_id = cache_key.rsplit(":", 1)[-1]
        async with self._factory() as session:
            row = (
                await session.execute(select(Worker).where(Worker.id == worker_id))
            ).scalar_one_or_none()
            self.visible_names[cache_key] = row.name if row is not None else None


@pytest.fixture
async def injected():
    """An app whose router carries the recording double (the D2 seam).

    Own engine over the same sqlite test DB (settings.DATABASE_URL, set
    by conftest before any app import) — separate connections, so the
    hook's reads observe committed state only. expire_on_commit=False
    mirrors the production/test factories: to_dict() stays safe after the
    handler's new in-body commit.
    """
    engine = create_async_engine(settings.DATABASE_URL)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    double = RecordingCacheOps(factory)

    test_app = FastAPI()
    test_app.include_router(
        create_worker_router("active", cache_enabled=True, cache_ops=double),
        prefix="/api/v1/active",
    )

    async def _override_session():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    test_app.dependency_overrides[get_session] = _override_session

    yield test_app, double

    await engine.dispose()


class TestInvalidationOrdering:
    """The regression proof: commit must precede invalidation (D2)."""

    async def test_update_invalidation_hook_sees_committed_new_name(
        self, injected, db_session: AsyncSession
    ):
        test_app, double = injected
        worker = Worker(id=str(uuid.uuid4()), name="before_rename", status="active")
        db_session.add(worker)
        await db_session.commit()

        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.put(
                f"/api/v1/active/workers/{worker.id}",
                json={"name": "after_rename"},
            )

        assert resp.status_code == 200
        assert resp.json()["name"] == "after_rename"
        # Invalidated exactly once, for this worker's key.
        assert double.invalidated == [f"worker:active:{worker.id}"]
        # The hook's independent read saw the COMMITTED new name. Against
        # the pre-fix ordering it would see "before_rename" (the uncommitted
        # write is invisible to a separate connection) — the regression.
        assert double.visible_names[double.invalidated[0]] == "after_rename"

    async def test_delete_invalidation_hook_sees_committed_removal(
        self, injected, db_session: AsyncSession
    ):
        test_app, double = injected
        worker = Worker(id=str(uuid.uuid4()), name="doomed_worker", status="active")
        db_session.add(worker)
        await db_session.commit()

        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.delete(f"/api/v1/active/workers/{worker.id}")

        assert resp.status_code == 200
        assert double.invalidated == [f"worker:active:{worker.id}"]
        # Row GONE at invalidation time = the delete committed first.
        # Pre-fix the hook would still see "doomed_worker".
        assert double.visible_names[double.invalidated[0]] is None


class TestFreshnessContract:
    """The spec scenarios on the normal cache_enabled=True app (D2).

    They pass pre-fix by construction — the ordering tests above are the
    regression proof; these lock the observable contract.
    """

    async def test_update_then_read_returns_updated_state(self, client: AsyncClient, active_worker: Worker):
        resp = await client.put(
            f"/api/v1/active/workers/{active_worker.id}",
            json={"name": "renamed_after_update"},
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "renamed_after_update"

        resp = await client.get(f"/api/v1/active/workers/{active_worker.id}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "renamed_after_update"

    async def test_delete_then_read_returns_404(self, client: AsyncClient, active_worker: Worker):
        resp = await client.delete(f"/api/v1/active/workers/{active_worker.id}")
        assert resp.status_code == 200

        resp = await client.get(f"/api/v1/active/workers/{active_worker.id}")
        assert resp.status_code == 404