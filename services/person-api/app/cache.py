import time

from aiocache import caches, Cache
from aiocache.serializers import JsonSerializer

from app.config import settings

caches.set_config(
    {
        "default": {
            "cache": "aiocache.SimpleMemoryCache",
            "serializer": {"class": "aiocache.serializers.JsonSerializer"},
            "plugins": [],
        }
    }
)

_cache: Cache = caches.get("default")

_hits = 0
_misses = 0
# D7 (sentinel-ops-v10): key -> monotonic expiry, not a bare key set. The
# set version overcounted: TTL-expired entries left the aiocache store
# while the key stayed in the set forever — `entries` reported dead keys
# and the set grew unbounded. set_worker records the same ttl aiocache
# uses; cache_stats prunes elapsed keys at every stats read.
_tracked: dict[str, float] = {}


async def get_worker(cache_key: str) -> dict | None:
    data = await _cache.get(cache_key)
    return data


async def set_worker(cache_key: str, data: dict, ttl: int) -> None:
    _tracked[cache_key] = time.monotonic() + ttl
    await _cache.set(cache_key, data, ttl=ttl)


async def invalidate_worker(cache_key: str) -> None:
    _tracked.pop(cache_key, None)
    await _cache.delete(cache_key)


async def flush_all() -> dict:
    """Clear every cached entry and tracked key (remediation flush_cache).

    Owned here, not in app.remediation: cache state's internals stay inside
    cache.py (D12 — no cross-module private reaches). Returns the post-flush
    stats; the flush_count bump belongs to the remediation endpoint.
    """
    await _cache.clear()
    _tracked.clear()
    return cache_stats()


def record_cache_hit() -> None:
    global _hits
    _hits += 1


def record_cache_miss() -> None:
    """Record a lookup that went to the database and found the item.

    Deliberately NOT called for lookups that end in 404 — a nonexistent
    resource is not a cache-policy miss.
    """
    global _misses
    _misses += 1


def cache_stats() -> dict:
    # D7: prune elapsed keys at every stats read — the count is truthful
    # to TTL granularity; residual millisecond drift self-heals on the
    # next read. Stays sync: both call sites (telemetry.py:32, flush_all)
    # are unchanged.
    now = time.monotonic()
    for key in [k for k, expiry in _tracked.items() if expiry <= now]:
        _tracked.pop(key, None)
    return {
        "hits": _hits,
        "misses": _misses,
        "entries": len(_tracked),
        "ttl": settings.CACHE_TTL,
    }
