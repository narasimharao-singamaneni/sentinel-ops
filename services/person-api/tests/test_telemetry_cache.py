import asyncio
import uuid

from httpx import AsyncClient

from app import cache


class TestCacheTelemetry:
    async def test_endpoint_returns_all_fields(self, client: AsyncClient):
        resp = await client.get("/api/v1/telemetry/cache")
        assert resp.status_code == 200
        data = resp.json()
        for field in ("hits", "misses", "entries", "ttl"):
            assert field in data, f"missing {field} in {data}"
        assert data["ttl"] == 600

    async def test_hit_and_miss_counters_move_with_traffic(self, client: AsyncClient, active_worker):
        before = (await client.get("/api/v1/telemetry/cache")).json()

        r1 = await client.get(f"/api/v1/active/workers/{active_worker.id}")
        assert r1.status_code == 200  # cache miss -> DB -> cached

        r2 = await client.get(f"/api/v1/active/workers/{active_worker.id}")
        assert r2.status_code == 200  # cache hit

        after = (await client.get("/api/v1/telemetry/cache")).json()
        assert after["misses"] == before["misses"] + 1
        assert after["hits"] == before["hits"] + 1

    async def test_404_read_does_not_increment_counters(self, client: AsyncClient):
        before = (await client.get("/api/v1/telemetry/cache")).json()

        resp = await client.get("/api/v1/active/workers/definitely-not-here")
        assert resp.status_code == 404

        after = (await client.get("/api/v1/telemetry/cache")).json()
        assert after["hits"] == before["hits"]
        assert after["misses"] == before["misses"]


class TestTrackedKeyExpiry:
    """D7 (sentinel-ops-v10): `entries` must not overcount TTL-expired keys.

    The old bare-key set kept every key forever — expired entries left the
    aiocache store while `entries` still counted them (verified defect:
    overcounting + unbounded growth). set_worker now records a monotonic
    expiry per key and cache_stats prunes elapsed keys at every stats read.
    """

    async def test_expired_entry_drops_from_entries_and_bookkeeping(self):
        key = f"expiry-probe:{uuid.uuid4().hex}"
        before = cache.cache_stats()["entries"]

        await cache.set_worker(key, {"name": "probe"}, ttl=1)
        assert cache.cache_stats()["entries"] == before + 1

        await asyncio.sleep(1.1)  # the entry's TTL has elapsed

        # Pruned at the stats read: the count drops by one, back to baseline.
        assert cache.cache_stats()["entries"] == before
        # The backing bookkeeping no longer holds the key.
        assert key not in cache._tracked

    async def test_invalidation_still_drops_the_key_immediately(self):
        key = f"expiry-probe:{uuid.uuid4().hex}"
        before = cache.cache_stats()["entries"]

        await cache.set_worker(key, {"name": "probe"}, ttl=60)
        assert cache.cache_stats()["entries"] == before + 1

        await cache.invalidate_worker(key)
        assert cache.cache_stats()["entries"] == before
        assert key not in cache._tracked
