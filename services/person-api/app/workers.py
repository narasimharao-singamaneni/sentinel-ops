import logging
import uuid
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.cache import (
    get_worker,
    set_worker,
    invalidate_worker,
    record_cache_hit,
    record_cache_miss,
)
from app.config import settings
from app.database import get_session
from app.models import Worker
from app.schemas import WorkerCreate, WorkerUpdate, WorkerOut, WorkerListResponse

logger = logging.getLogger(__name__)


# D2 (sentinel-ops-v10 M2): constructor-injection seam for the read-cache
# ops. Default None keeps the module-level functions from app.cache —
# production behavior unchanged. The ordering regression test (D2) injects
# a recording double whose invalidate hook reads the worker row through an
# INDEPENDENT session: seeing the post-mutation value proves commit
# preceded invalidation. Zero-mock rule: constructor argument only.
_DEFAULT_CACHE_OPS = SimpleNamespace(
    get_worker=get_worker,
    set_worker=set_worker,
    invalidate_worker=invalidate_worker,
    record_cache_hit=record_cache_hit,
    record_cache_miss=record_cache_miss,
)


def create_worker_router(
    worker_status: str,
    *,
    cache_enabled: bool = False,
    default_limit: int = 20,
    cache_ops=None,
) -> APIRouter:
    router = APIRouter()
    ops = cache_ops if cache_ops is not None else _DEFAULT_CACHE_OPS

    @router.post(
        "/workers",
        response_model=WorkerOut,
        status_code=status.HTTP_201_CREATED,
        summary=f"Create a {worker_status} worker",
    )
    async def create_worker(worker_in: WorkerCreate, session: AsyncSession = Depends(get_session)):
        if worker_in.status != worker_status:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Status must be '{worker_status}' for this endpoint",
            )
        worker = Worker(id=str(uuid.uuid4()), name=worker_in.name, status=worker_status)
        session.add(worker)
        try:
            await session.flush()
            await session.refresh(worker)
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Worker with the requested data already exists",
            )

        out = WorkerOut(**worker.to_dict())
        return out

    @router.get("/workers/{worker_id}", response_model=WorkerOut, summary=f"Get a {worker_status} worker")
    async def get_worker_by_id(worker_id: str, session: AsyncSession = Depends(get_session)):
        if cache_enabled:
            cache_key = f"worker:{worker_status}:{worker_id}"
            cached = await ops.get_worker(cache_key)
            if cached:
                ops.record_cache_hit()
                return WorkerOut(**cached)

        stmt = select(Worker).where(Worker.id == worker_id, Worker.status == worker_status)
        result = await session.execute(stmt)
        worker = result.scalar_one_or_none()

        if not worker:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker not found")

        data = worker.to_dict()
        out = WorkerOut(**data)

        if cache_enabled:
            cache_key = f"worker:{worker_status}:{worker_id}"
            ops.record_cache_miss()
            await ops.set_worker(cache_key, out.model_dump(mode="json"), ttl=settings.CACHE_TTL)

        return out

    @router.put("/workers/{worker_id}", response_model=WorkerOut, summary=f"Update a {worker_status} worker")
    async def update_worker(worker_id: str, worker_in: WorkerUpdate, session: AsyncSession = Depends(get_session)):
        stmt = select(Worker).where(Worker.id == worker_id, Worker.status == worker_status)
        result = await session.execute(stmt)
        worker = result.scalar_one_or_none()

        if not worker:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker not found")

        if worker_in.name is not None:
            worker.name = worker_in.name
        if worker_in.status is not None:
            if worker_in.status != worker_status:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Status must be '{worker_status}' for this endpoint",
                )
            worker.status = worker_in.status

        try:
            await session.flush()
            await session.refresh(worker)
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Update caused a conflict",
            )

        # M2 (sentinel-ops-v10 D2): commit INSIDE the handler BEFORE the
        # invalidation. With invalidation riding on the get_session
        # teardown commit, a reader arriving in the invalidate→commit
        # window would repopulate the cache with the pre-mutation row
        # (READ COMMITTED) and the stale entry would live a full TTL past
        # the mutation. expire_on_commit=False keeps to_dict() safe after.
        await session.commit()

        if cache_enabled:
            cache_key = f"worker:{worker_status}:{worker_id}"
            await ops.invalidate_worker(cache_key)

        out = WorkerOut(**worker.to_dict())
        return out

    @router.delete("/workers/{worker_id}", summary=f"Delete a {worker_status} worker")
    async def delete_worker(worker_id: str, session: AsyncSession = Depends(get_session)):
        stmt = select(Worker).where(Worker.id == worker_id, Worker.status == worker_status)
        result = await session.execute(stmt)
        worker = result.scalar_one_or_none()

        if not worker:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker not found")

        await session.delete(worker)
        await session.flush()

        # M2 (sentinel-ops-v10 D2): same ordering as update_worker —
        # commit before invalidating, so a repopulating reader can never
        # cache the pre-delete row.
        await session.commit()

        if cache_enabled:
            cache_key = f"worker:{worker_status}:{worker_id}"
            await ops.invalidate_worker(cache_key)

        return {"message": "Worker deleted successfully"}

    @router.get("/workers", response_model=WorkerListResponse, summary=f"List {worker_status} workers")
    async def list_workers(
        limit: int = default_limit,
        offset: int = 0,
        session: AsyncSession = Depends(get_session),
    ):
        if limit <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Limit must be greater than 0",
            )
        if offset < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Offset must be non-negative",
            )
        max_limit = settings.MAX_PAGE_SIZE
        if limit > max_limit:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Limit cannot exceed {max_limit}",
            )

        count_stmt = select(func.count()).select_from(Worker).where(Worker.status == worker_status)
        count_result = await session.execute(count_stmt)
        total = count_result.scalar()

        data_stmt = (
            select(Worker)
            .where(Worker.status == worker_status)
            .order_by(Worker.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await session.execute(data_stmt)
        workers = result.scalars().all()

        out_workers = [WorkerOut(**w.to_dict()) for w in workers]

        return WorkerListResponse(workers=out_workers, total=total)

    return router