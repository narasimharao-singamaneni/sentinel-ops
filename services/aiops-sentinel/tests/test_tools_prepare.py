"""build_dry_run (Task 4.1, prepare/low): pure payload construction that
freezes the reconcile baseline from LIVE telemetry — never mutates, never
writes, refuses unsupported targets instead of inventing a preview."""

from __future__ import annotations

import httpx
import pytest

from aiops_sentinel.tools.handlers import build_dry_run
from aiops_sentinel.tools.models import BuildDryRunIn
from aiops_sentinel.tools.registry import ToolError

from conftest import person_api_cache, person_api_pool


async def test_build_dry_run_flush_cache_freezes_flush_baseline(remote, deps):
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=7))
    out = await build_dry_run(
        BuildDryRunIn(action="flush_cache", target="person-api"), deps
    )
    assert out.action == "flush_cache"
    assert out.target == "person-api"
    assert out.preview["flush_count_before"] == 7
    # The preview describes the effect honestly (entries gone, no rollback).
    assert "cache" in out.preview["expected_effect"]
    assert "no rollback" in out.preview["expected_effect"]
    # No rollback path exists — the approver sees the truth.
    assert out.reversible is False
    # Built at diagnose_rca, before any approval row exists.
    assert out.approval_id is None
    # Prepare never mutates: exactly one GET, no POST.
    assert deps and remote.paths_called() == ["GET /api/v1/telemetry/cache"]


async def test_build_dry_run_reset_pool_freezes_reset_baseline(remote, deps):
    remote.route("GET", "/api/v1/telemetry/pool", person_api_pool(reset_count=2))
    out = await build_dry_run(
        BuildDryRunIn(action="reset_pool", target="person-api"), deps
    )
    assert out.preview["reset_count_before"] == 2
    assert "pool" in out.preview["expected_effect"].lower()


async def test_build_dry_run_unknown_target_is_tool_error(deps, remote):
    with pytest.raises(ToolError, match="unsupported target"):
        await build_dry_run(BuildDryRunIn(action="flush_cache", target="other"), deps)
    # Refused BEFORE touching telemetry — no fabricated baseline.
    assert remote.paths_called() == []


async def test_build_dry_run_telemetry_down_is_tool_error(remote, deps):
    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/api/v1/telemetry/cache", dead)
    with pytest.raises(ToolError, match="build_dry_run failed"):
        await build_dry_run(
            BuildDryRunIn(action="flush_cache", target="person-api"), deps
        )


async def test_build_dry_run_non_integer_baseline_is_tool_error(remote, deps):
    remote.route(
        "GET", "/api/v1/telemetry/cache", httpx.Response(200, json={
            "hits": 0, "misses": 0, "entries": 0, "ttl": 60,
            "flush_count": "not-an-int",
        })
    )
    with pytest.raises(ToolError, match="not an integer"):
        await build_dry_run(
            BuildDryRunIn(action="flush_cache", target="person-api"), deps
        )