"""Task 4.1 — the remediation surface Sentinel's execute_remediation POSTs to.

Covers: the whitelisted actions mutate and bump their monotonic counters
(exposed additively via /api/v1/telemetry/{cache,pool}); unknown actions
answer 404 and never 5xx; counters never move on a rejected action.

v4 D1: the POST is gated by the control-plane token — every POST here rides
``control_client`` (SENTINEL_CONTROL_TOKEN configured + Bearer header). The
auth matrix itself (503 unconfigured / 401 missing-mismatched) lives in
test_remediation_auth.py; the read surface (telemetry GETs) needs no token
and stays on the plain client.
"""

import httpx
import pytest

from app import cache
from app.remediation import _counters


class TestFlushCache:
    """+v: flush_cache clears the cache and bumps flush_count."""

    async def test_flush_clears_entries_and_bumps_counter(self, control_client: httpx.AsyncClient):
        await cache.set_worker("rem:worker:1", {"name": "flushed"}, ttl=60)
        before_telemetry = (await control_client.get("/api/v1/telemetry/cache")).json()
        assert before_telemetry["entries"] >= 1

        resp = await control_client.post("/api/v1/remediation/flush_cache")

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "flush_cache"
        assert body["applied_at"].endswith("Z")
        after = (await control_client.get("/api/v1/telemetry/cache")).json()
        assert after["entries"] == 0
        assert after["flush_count"] == before_telemetry["flush_count"] + 1
        assert await cache.get_worker("rem:worker:1") is None  # entry actually gone

    async def test_counter_is_monotonic_across_flushes(self, control_client: httpx.AsyncClient):
        before = _counters["flush_count"]
        for _ in range(2):
            resp = await control_client.post("/api/v1/remediation/flush_cache")
            assert resp.status_code == 200
        after = (await control_client.get("/api/v1/telemetry/cache")).json()
        assert after["flush_count"] == _counters["flush_count"]
        assert _counters["flush_count"] >= before + 2


class TestResetPool:
    """+v: reset_pool disposes the engine pool and bumps reset_count."""

    async def test_reset_pool_bumps_counter(self, control_client: httpx.AsyncClient):
        before_telemetry = (await control_client.get("/api/v1/telemetry/pool")).json()

        resp = await control_client.post("/api/v1/remediation/reset_pool")

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "reset_pool"
        assert body["checked_out"] == 0
        after = (await control_client.get("/api/v1/telemetry/pool")).json()
        assert after["reset_count"] == before_telemetry["reset_count"] + 1

    async def test_api_still_serves_after_reset(self, control_client: httpx.AsyncClient):
        await control_client.post("/api/v1/remediation/reset_pool")
        resp = await control_client.get("/health")
        assert resp.status_code == 200


class TestUnknownAction:
    """-v: anything outside the whitelist is 404, never 5xx, no counter moves.
    (Authenticated — the gate must let the request through to the whitelist
    check; an unauthenticated caller gets 401 before ever learning the
    whitelist, covered in test_remediation_auth.py.)"""

    @pytest.mark.parametrize("action", ["drop_table", "", "FLUSH_CACHE", "flush-cache"])
    async def test_unknown_action_returns_404(self, control_client: httpx.AsyncClient, action: str):
        flush_before = _counters["flush_count"]
        reset_before = _counters["reset_count"]

        resp = await control_client.post(f"/api/v1/remediation/{action}")

        assert resp.status_code == 404
        assert _counters["flush_count"] == flush_before
        assert _counters["reset_count"] == reset_before

    async def test_get_on_remediation_path_is_not_allowed(self, client: httpx.AsyncClient):
        resp = await client.get("/api/v1/remediation/flush_cache")
        assert resp.status_code in (404, 405)  # never 2xx, never 5xx