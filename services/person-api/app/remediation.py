"""Operational remediation surface — person-api's only mutating HTTP endpoint
(sentinel-ops v2, Task 4.1; decision: production endpoint, not test-gated).

``POST /api/v1/remediation/{action}`` is what Sentinel's ``execute_remediation``
tool POSTs to. The two whitelisted actions mutate in-process state that has no
other HTTP surface:

- ``flush_cache`` — clears the aiocache entry store + tracked keys
  (``app.cache.flush_all`` owns the internals; no cross-module privates).
- ``reset_pool``  — disposes the SQLAlchemy async engine's pooled connections
  and resets the concurrency semaphore to its initial state. In-flight
  requests may see their connections recycled — at reference scale
  (localhost, low concurrency) that is the intended blast radius of a pool
  reset.

Each action bumps a monotonic counter (``flush_count`` / ``reset_count``)
exposed additively through ``/api/v1/telemetry/{cache,pool}``. The counters
exist because idle telemetry cannot prove application: ``checked_out == 0``
looks identical before and after a pool reset and ``entries == 0`` is the
common idle cache state. Sentinel's reconcile handlers (design D14) compare a
live snapshot against the frozen dry-run expectation and must not invent
proof — a counter strictly greater than the frozen ``*_before`` value proves
the mutation landed after the decision.

Never-5xx posture: unknown actions answer 404; the mutation runs before the
counter bump, so a handler error surfaces as 500 with the counter UNBUMPED
(Sentinel then records UNKNOWN and reconciliation proves non-application).
"""

from __future__ import annotations

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

import app.middleware as middleware_module
from app import cache
from app.config import settings
from app.database import engine

router = APIRouter(prefix="/api/v1/remediation", tags=["remediation"])

_WHITELIST = ("flush_cache", "reset_pool")


def require_control_token(request: Request) -> None:
    """v4 D1/D2 — the control-plane gate on the ONLY mutating endpoint
    (same semantics as Sentinel's ``require_control_token``: the shared
    secret rides ``Authorization: Bearer <token>``; unconfigured server ->
    **503** naming ``SENTINEL_CONTROL_TOKEN`` — fail closed AND visible;
    missing/mismatched credential -> **401**). Constant-time comparison
    over UTF-8 bytes: ``hmac.compare_digest`` raises TypeError on
    non-ASCII ``str`` (which would 500 — the never-5xx posture forbids
    it), so both sides encode. Read-only surfaces (telemetry, counters,
    health, worker listings) never consult the token."""
    configured = settings.SENTINEL_CONTROL_TOKEN
    if not configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "control plane unconfigured: SENTINEL_CONTROL_TOKEN is not "
                "set on this server — mutators fail closed"
            ),
        )
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise HTTPException(
            status_code=401,
            detail="missing or malformed Authorization: Bearer credential",
        )
    if not hmac.compare_digest(presented.encode("utf-8"), configured.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid control token")

# Monotonic application counters — the reconcile proof surface (docstring).
# Single writer: the handlers below. Read via counters() by telemetry.
_counters = {"flush_count": 0, "reset_count": 0}


def counters() -> dict:
    """Snapshot of the application counters (additive telemetry fields)."""
    return dict(_counters)


@router.post("/{action}", dependencies=[Depends(require_control_token)])
async def remediate(action: str) -> dict:
    """Apply a whitelisted remediation action; 404 for anything else.
    v4 D1: gated by ``require_control_token`` BEFORE the whitelist check —
    an unauthenticated caller never learns the whitelist."""
    if action == "flush_cache":
        result = await _flush_cache()
    elif action == "reset_pool":
        result = await _reset_pool()
    else:
        raise HTTPException(
            status_code=404,
            detail=(
                f"unknown remediation action {action!r}; "
                f"whitelisted: {', '.join(_WHITELIST)}"
            ),
        )
    now = datetime.now(timezone.utc)
    applied_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    return {"action": action, "applied_at": applied_at, **result}


async def _flush_cache() -> dict:
    """Clear every cached entry; bump flush_count only after the mutation."""
    stats = await cache.flush_all()
    _counters["flush_count"] += 1
    return {**stats, "flush_count": _counters["flush_count"]}


async def _reset_pool() -> dict:
    """Dispose pooled DB connections + reset the concurrency semaphore."""
    await engine.dispose()
    middleware_module.reset_semaphore()
    _counters["reset_count"] += 1
    return {
        "pool_size": engine.pool.size(),
        "checked_out": engine.pool.checkedout(),
        "reset_count": _counters["reset_count"],
    }