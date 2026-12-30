# person-api Service Guide

person-api is the instrumented reference target of the Sentinel-Ops stack: a FastAPI worker-CRUD service bound to `127.0.0.1:8002`, backed by PostgreSQL on `:5432`. It is deliberately ordinary — the point is that a *real* fault in a *real* service flows through the AIOps loop. Its distinguishing features:

- a **concurrency limiter** (semaphore, 10 slots, 503 on timeout)
- an **engine-wide DB query timeout guard** (`statement_timeout` on every connection)
- a **read cache** with truthful TTL-aware telemetry (active workers only)
- **pool/cache telemetry endpoints** that double as the reconcile proof surface
- a **token-gated remediation endpoint** — the only mutating HTTP surface
- a **5xx-only Sentinel error reporter** that feeds the loop

Source of truth for the stack: [architecture.md](../dev/architecture.md). Related: [Error reporting & observability](../concepts/observability.md), [Incident lifecycle](../guide/incident-lifecycle.md), [Configuration reference](../reference/configuration.md), [HITL & execution](../concepts/hitl-and-execution.md). The API spec at `services/person-api/docs/api_specification.md` exists but is partially stale — [architecture.md §17](../dev/architecture.md) flags the README's test count and env table; treat this doc + the code as current.

## Endpoint table

Built from the verbatim route registrations in `services/person-api/app/main.py` and the routers it mounts:

| Method | Path | Auth | Cache | Purpose |
|---|---|---|---|---|
| GET | `/` | — | — | Redirect to `/docs` |
| GET | `/health` | — | — | Liveness: `{"status": "healthy"}` |
| POST | `/api/v1/active/workers` | — | — | Create an `active` worker (409 on conflict) |
| GET | `/api/v1/active/workers` | — | — | List active workers (limit/offset, `total`) |
| GET | `/api/v1/active/workers/{id}` | — | read-through | Get one active worker |
| PUT | `/api/v1/active/workers/{id}` | — | invalidate | Update an active worker |
| DELETE | `/api/v1/active/workers/{id}` | — | invalidate | Delete an active worker |
| POST | `/api/v1/inactive/workers` | — | — | Create an `inactive` worker |
| GET | `/api/v1/inactive/workers` | — | — | List inactive workers |
| GET | `/api/v1/inactive/workers/{id}` | — | — | Get one inactive worker |
| PUT | `/api/v1/inactive/workers/{id}` | — | — | Update an inactive worker |
| DELETE | `/api/v1/inactive/workers/{id}` | — | — | Delete an inactive worker |
| GET | `/api/v1/telemetry/pool` | — | — | DB pool + concurrency + `reset_count` |
| GET | `/api/v1/telemetry/cache` | — | — | Cache hits/misses/entries + `flush_count` |
| POST | `/api/v1/remediation/{action}` | `Bearer SENTINEL_CONTROL_TOKEN` | — | Whitelisted mutation: `flush_cache`, `reset_pool` |
| GET | `/test/delay` | test mode only | — | Sleep `delay` seconds (fault injection) |
| GET | `/test/db-delay` | test mode only | — | Real `pg_sleep(N)`; 504 past `DB_QUERY_TIMEOUT` |

The two worker routers are the same factory, mounted twice with different cache posture (`services/person-api/app/main.py`):

```python
app.include_router(
    create_worker_router("active", cache_enabled=True, default_limit=settings.DEFAULT_PAGE_SIZE),
    prefix="/api/v1/active",
    tags=["active_workers"],
)

app.include_router(
    create_worker_router("inactive", cache_enabled=False, default_limit=settings.DEFAULT_PAGE_SIZE),
    prefix="/api/v1/inactive",
    tags=["inactive_workers"],
)
```

Read-only surfaces (worker listings, telemetry, health) never consult the control token; the only mutating endpoint is `/api/v1/remediation/{action}`.

## Middleware stack

All five middlewares are raw ASGI (no `BaseHTTPMiddleware` anywhere) for two stated reasons: tail latency under concurrency, and the Starlette cancel-scope crash. Registration order in `services/person-api/app/main.py` — remember `add_middleware` inserts at the *front* of the stack, so the last registration is outermost:

```python
app.add_middleware(ConcurrencyLimiterMiddleware)

# --- OpenTelemetry Tracing ---
_tracer = configure_tracer()

# Instrument FastAPI automatically (creates spans for every request)
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # noqa: E402

FastAPIInstrumentor.instrument_app(app)

# Mark 4xx/5xx responses as ERROR on the span (instrumentor only marks exceptions)
from app.otel_middleware import OtelStatusMiddleware  # noqa: E402

app.add_middleware(OtelStatusMiddleware)

# Error reporting sits inside request-id (reads the request id from scope
# state) and outside the concurrency limiter (sees rejected 503 responses).
app.add_middleware(SentinelErrorReporterMiddleware)

# Request identity (X-Request-ID) then structured request logging, outermost.
app.add_middleware(RequestIdMiddleware)
app.add_middleware(StructuredRequestLoggingMiddleware)
```

Effective request path (outermost first):

```mermaid
graph TD
    IN[Request] --> INST[FastAPIInstrumentor<br/>opens server span]
    INST --> LOG[StructuredRequestLoggingMiddleware<br/>8-field JSON line per request]
    LOG --> RID[RequestIdMiddleware<br/>X-Request-ID in / out]
    RID --> ER[SentinelErrorReporterMiddleware<br/>5xx / unhandled exceptions]
    ER --> OS[OtelStatusMiddleware<br/>4xx/5xx marks span ERROR]
    OS --> CL[ConcurrencyLimiterMiddleware<br/>semaphore, 503 on timeout]
    CL --> ROUTES[Routes: workers / telemetry / remediation / test]
```

The nesting is load-bearing and documented at each site: the reporter must sit **inside** request-id (it reads `scope["state"]["request_id"]`) and **outside** the limiter (so limiter-rejected 503s are reported too — those carry no route at all). Deep dive on the reporting side: [observability.md](../concepts/observability.md).

## Concurrency limiter

`services/person-api/app/middleware.py` — raw ASGI, module-global semaphore:

```python
logger = setup_logger()
_semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT)

SKIP_PATHS = (
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/favicon.ico",
    "/api/v1/telemetry/pool",
    "/api/v1/telemetry/cache",
)
```

Note the telemetry endpoints are skip-listed: the reconcile proof surface must stay reachable while the system is saturated. Acquisition and the 503:

```python
        # Capture the semaphore ONCE per request: reset_pool swaps the module
        # global mid-request, and a release that re-read the global would
        # release the NEW semaphore (inflating it past MAX_CONCURRENT and
        # skewing telemetry). Acquire/release must name the same object.
        semaphore = _semaphore
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=settings.SEMAPHORE_TIMEOUT)
        except asyncio.TimeoutError:
            response = JSONResponse(
                status_code=503,
                content={"detail": "Too many concurrent requests. Please try again shortly."},
            )
            await response(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        finally:
            semaphore.release()
```

Two accessors support tests and telemetry:

```python
def reset_semaphore() -> None:
    """Reset the semaphore to its initial state. For test isolation."""
    global _semaphore
    _semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT)


def concurrency_in_use() -> int:
    """Slots currently held by in-flight requests.

    The semaphore starts at MAX_CONCURRENT and decrements per acquire, so
    in-use is the deficit. The accessor OWNS the computation and the
    private reach (D12 — no cross-module private access): callers never
    touch ``_semaphore`` themselves. It reads the module global at CALL
    time — ``reset_semaphore`` swaps it, and the next read sees the new
    object (test isolation holds).
    """
    return max(0, settings.MAX_CONCURRENT - _semaphore._value)
```

Behavior in one flow:

```mermaid
graph LR
    R[HTTP request] --> SKIP{path in SKIP_PATHS?}
    SKIP -->|yes| PASS[pass through]
    SKIP -->|no| ACQ{acquire within<br/>SEMAPHORE_TIMEOUT}
    ACQ -->|slot available| RUN[run app, release in finally]
    ACQ -->|timeout| R503[503 Too many concurrent requests]
    R503 --> ER[error reporter sees the 503]
```

## Database engine and the timeout guard

`services/person-api/app/database.py` — the engine-wide guard (comment H3) puts `statement_timeout` on **every** connection, so every real query is bounded, not just the fault-injection route:

```python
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
```

Note `pool_size=settings.MAX_CONCURRENT` — the pool is sized to the limiter, and sessions commit on teardown:

```python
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
```

The schema is manual DDL (no Alembic anywhere in the repo — see [architecture.md](../dev/architecture.md)). The `Worker` model (`services/person-api/app/models.py`) stores UUIDs as `String(36)` "for PostgreSQL/SQLite compatibility" and indexes `status` and `name`.

## Worker router: caching and the commit-before-invalidate rule

`create_worker_router` in `services/person-api/app/workers.py` is the whole CRUD surface. The read path (active only) is read-through caching with hit/miss accounting:

```python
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
```

The mutation path carries the ordering rule (decision D2, sentinel-ops-v10) that makes the cache safe — commit **before** invalidating:

```python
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
```

The cache functions themselves are injectable per router (`cache_ops=` parameter) — the zero-mock rule's sanctioned seam ("constructor argument only", comment D2 above `_DEFAULT_CACHE_OPS` in `workers.py`).

### Cache internals

`services/person-api/app/cache.py` uses `aiocache.SimpleMemoryCache` with a JSON serializer. The tracked-key dict is TTL-aware (decision D7 — a previous key-set version leaked dead keys):

```python
_hits = 0
_misses = 0
# D7 (sentinel-ops-v10): key -> monotonic expiry, not a bare key set. The
# set version overcounted: TTL-expired entries left the aiocache store
# while the key stayed in the set forever — `entries` reported dead keys
# and the set grew unbounded. set_worker records the same ttl aiocache
# uses; cache_stats prunes elapsed keys at every stats read.
_tracked: dict[str, float] = {}
```

`flush_all()` (owned here, not in `remediation.py` — D12 no cross-module privates) clears entries + tracked keys and returns post-flush stats. `record_cache_miss` is deliberately not called for 404 lookups ("a nonexistent resource is not a cache-policy miss").

## Telemetry endpoints

`services/person-api/app/telemetry.py` — both fields that matter for reconciliation are monotonic counters, because idle telemetry cannot prove application:

```python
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
```

## Remediation endpoint

`services/person-api/app/remediation.py` is the service's only mutating HTTP endpoint — where Sentinel's `execute_remediation` lands. Module docstring states the design:

```python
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
```

The token gate (v4) — unconfigured server fails closed with 503, bad credential with 401, constant-time compare:

```python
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
```

And the dispatch — auth **before** the whitelist check, so an unauthenticated caller never learns the whitelist:

```python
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
```

> Note: person-api keeps its own copy of the action whitelist (`_WHITELIST = ("flush_cache", "reset_pool")`) while Sentinel's policy module keeps `_ACTION_RISK` — two lists that must be kept in sync by hand when adding an action. See [policy gate](../concepts/policy-gate.md) and [HITL & execution](../concepts/hitl-and-execution.md).

## Test-mode fault injection

`services/person-api/app/test_routes.py` — `/test/*` routes mount only under the single test-mode switch, so "the production route table carries no fault-injection endpoints":

```python
def create_test_router() -> APIRouter | None:
    """Build the /test/* router, or None when test mode is off (M3 gate)."""
    if not is_test_mode():
        return None
```

`GET /test/db-delay` runs a real `pg_sleep(N)`; two cancellation paths converge on the same 504 — the explicit `asyncio.wait_for` guard and the engine-wide `statement_timeout` (asyncpg `QueryCanceledError`, SQLSTATE 57014). SQLite returns 503 "engine unsupported". The switch itself lives in `services/person-api/app/otel.py`:

```python
def is_test_mode() -> bool:
    """The single test-mode gate (M3).

    Fault-injection routes (/test/*) and get_test_exporter() exist only
    when this returns True; the production route table carries no
    fault-injection endpoints. One switch, one definition — configure_tracer,
    the test router factory, and get_test_exporter all read it here.
    """
    return os.getenv("OTEL_TEST_MODE") == "1" or os.getenv("TESTING") == "true"
```

## Configuration

`services/person-api/app/config.py` (pydantic-settings, `.env` aware):

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://localhost:5432/person_api` | SQLAlchemy async URL |
| `MAX_CONCURRENT` | `10` | Semaphore slots = DB `pool_size` |
| `SEMAPHORE_TIMEOUT` | `3.0` | Seconds to wait for a slot before 503 |
| `DB_QUERY_TIMEOUT` | `1.0` | Seconds → engine-wide `statement_timeout` (ms) |
| `SENTINEL_URL` | `None` | Reporter target; unset = reporting is a no-op |
| `SENTINEL_CONTROL_TOKEN` | `None` | Shared control-plane secret (remediation gate; reporter header) |
| `CACHE_TTL` | `600` | Read-cache TTL seconds (active workers) |
| `DEFAULT_PAGE_SIZE` | `20` | List default limit |
| `MAX_PAGE_SIZE` | `100` | List limit ceiling |

Full stack-wide env matrix: [configuration.md](../reference/configuration.md).

## Test coverage

`services/person-api/tests/` — 16 files; purposes from module docstrings (the suite is never mocked: doubles enter via constructor injection or real loopback receivers):

| File | Covers |
|---|---|
| `test_active.py` / `test_inactive.py` | CRUD + status validation per router |
| `test_factory.py` | Router factory: active/inactive visibility isolation |
| `test_concurrency.py` | 10 concurrent succeed; 11th rejected (503) |
| `test_db_timeout.py` | `statement_timeout` guard + `/test/db-delay` (504 vs 503 on SQLite) |
| `test_cache_consistency.py` | D2 commit-before-invalidate ordering + freshness contract |
| `test_telemetry.py` / `test_endpoint_telemetry.py` | Span generation for every endpoint incl. `/health` |
| `test_telemetry_pool.py` / `test_telemetry_cache.py` | Telemetry fields; in-use tracking; hit/miss counters |
| `test_error_reporter.py` | Reporter vs a **real** loopback uvicorn receiver (no patching) |
| `test_remediation.py` | Whitelisted actions mutate + bump counters |
| `test_remediation_auth.py` | Token gate: 503 unconfigured / 401 missing / 401 mismatch |
| `test_request_id.py` | X-Request-ID generation, echo, uniqueness |
| `test_logging.py` | 8-field structured JSON request lines |
| `test_otel_fallback.py` | M6/D6: production span fallback bounded and loud |

## Where to learn more

| Topic | Doc |
|---|---|
| Error reporting, OTel, trace identity | [observability.md](../concepts/observability.md) |
| End-to-end incident path | [incident-lifecycle.md](../guide/incident-lifecycle.md) |
| Remediation from Sentinel's side | [hitl-and-execution.md](../concepts/hitl-and-execution.md) |
| Repo-level design decisions | [architecture.md](../dev/architecture.md) |