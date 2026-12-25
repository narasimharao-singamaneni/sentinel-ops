"""Reconcile handlers (Task 4.1, D14/F1): the verdict is derived from the
target's OWN live counter against the frozen dry-run baseline — never
invented proof. applied=True proves application; == baseline proves
non-application; unreachable/uninterpretable -> None (dashboard flag
stands, no automatic retry ever)."""

from __future__ import annotations

import json

import httpx
import pytest

from aiops_sentinel.tools.handlers import (
    reconcile_flush_cache,
    reconcile_reset_pool,
)
from aiops_sentinel.tools.registry import ToolError  # noqa: F401 — surface import check

from conftest import person_api_cache, person_api_pool


def _operation(dry_run: dict) -> dict:
    return {"dry_run_json": json.dumps(dry_run), "action": dry_run["action"]}


_FLUSH_OP = _operation({
    "action": "flush_cache",
    "target": "person-api",
    "preview": {"expected_effect": "x", "flush_count_before": 3},
    "reversible": False,
    "approval_id": None,
})
_RESET_OP = _operation({
    "action": "reset_pool",
    "target": "person-api",
    "preview": {"expected_effect": "x", "reset_count_before": 1},
    "reversible": False,
    "approval_id": None,
})


async def test_flush_cache_counter_advanced_proves_applied(remote, deps):
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=4))
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is True
    assert verdict["evidence"]["flush_count_before"] == 3
    assert verdict["evidence"]["live"]["flush_count"] == 4


async def test_flush_cache_counter_unchanged_proves_not_applied(remote, deps):
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=3))
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is False


async def test_flush_cache_counter_backwards_is_uninterpretable(remote, deps):
    # person-api restarted: its monotonic counters reset to 0.
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=0))
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is None
    assert "backwards" in verdict["evidence"]["reason"]


async def test_flush_cache_unreachable_target_is_undecidable(remote, deps):
    def dead(request):
        raise httpx.ConnectError("connection refused")

    remote.route("GET", "/api/v1/telemetry/cache", dead)
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is None
    assert "unreachable" in verdict["evidence"]["reason"]


async def test_flush_cache_status_fault_still_reads_unreachable(remote, deps, caplog):
    """v9 m8: raise_for_status faults (5xx) remain "unreachable" — the
    endpoint failed to serve — and are now LOGGED (the old blanket except
    swallowed every fault silently)."""
    remote.route(
        "GET",
        "/api/v1/telemetry/cache",
        httpx.Response(500, json={"detail": "boom"}),
    )
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is None
    assert "unreachable" in verdict["evidence"]["reason"]
    assert "reconcile telemetry fetch failed" in caplog.text


async def test_flush_cache_malformed_payload_is_not_mislabeled_unreachable(
    remote, deps, caplog
):
    """v9 m8: a 200 with a wrong-shaped body is a PAYLOAD fault — the
    verdict says so and logs it. The blanket except used to mislabel
    JSON/KeyError/TypeError faults as "unreachable", sending operators to
    the wrong host."""
    remote.route(
        "GET", "/api/v1/telemetry/cache", httpx.Response(200, json={"wrong": 1})
    )
    verdict = await reconcile_flush_cache(_FLUSH_OP, deps)
    assert verdict["applied"] is None
    assert "payload unusable" in verdict["evidence"]["reason"]
    assert "unreachable" not in verdict["evidence"]["reason"]
    assert "payload unusable" in caplog.text


async def test_flush_cache_missing_baseline_is_uninterpretable(remote, deps):
    remote.route("GET", "/api/v1/telemetry/cache", person_api_cache(flush_count=9))
    op = _operation({"action": "flush_cache", "preview": {}, "reversible": False})
    verdict = await reconcile_flush_cache(op, deps)
    assert verdict["applied"] is None
    assert "baseline" in verdict["evidence"]["reason"]


async def test_reset_pool_reconciles_against_pool_telemetry(remote, deps):
    remote.route("GET", "/api/v1/telemetry/pool", person_api_pool(reset_count=2))
    verdict = await reconcile_reset_pool(_RESET_OP, deps)
    assert verdict["applied"] is True
    assert verdict["evidence"]["live"]["reset_count"] == 2
    # The pool handler reads the POOL endpoint, never the cache one.
    assert "GET /api/v1/telemetry/pool" in remote.paths_called()


async def test_reconcile_handlers_are_registered_on_the_mutate_entry():
    from aiops_sentinel.tools import build_registry

    reconcile = build_registry()["execute_remediation"].reconcile
    assert set(reconcile) == {"flush_cache", "reset_pool"}