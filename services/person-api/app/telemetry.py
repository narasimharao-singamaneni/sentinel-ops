from fastapi import APIRouter

import app.middleware as middleware_module
from app import cache, remediation
from app.config import settings
from app.database import engine

router = APIRouter(prefix="/api/v1/telemetry", tags=["telemetry"])


@router.get("/pool")
async def pool_telemetry():
    pool = engine.pool
    return {
        "pool_size": pool.size(),
        "checked_out": pool.checkedout(),
        "overflow": pool.overflow(),
        "concurrency_max": settings.MAX_CONCURRENT,
        "concurrency_in_use": middleware_module.concurrency_in_use(),
        "wait_timeout_ms": settings.SEMAPHORE_TIMEOUT * 1000,
        # v2 task 4.1 — monotonic application counter: the reconcile proof
        # surface (idle checked_out==0 cannot distinguish a reset).
        "reset_count": remediation.counters()["reset_count"],
    }


@router.get("/cache")
async def cache_telemetry():
    # v2 task 4.1 — additive flush_count: the reconcile proof surface for
    # flush_cache (idle entries==0 cannot distinguish a flush).
    return cache.cache_stats() | {"flush_count": remediation.counters()["flush_count"]}
