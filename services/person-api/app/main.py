from fastapi import FastAPI
from starlette.responses import RedirectResponse

from app.config import settings
from app.core.logging import setup_logger
from app.error_reporter import SentinelErrorReporterMiddleware
from app.http_middleware import RequestIdMiddleware, StructuredRequestLoggingMiddleware
from app.middleware import ConcurrencyLimiterMiddleware
from app.otel import configure_tracer
from app.schemas import ErrorDetail
from app.remediation import router as remediation_router
from app.telemetry import router as telemetry_router
from app.test_routes import create_test_router
from app.workers import create_worker_router

logger = setup_logger()

app = FastAPI(
    title="Person API",
    version="1.0.1",
    description=(
        "API for managing corporate workers. "
        "Scalable to 50K active and 150K inactive employees. "
        "Supports up to 10 concurrent requests. "
        "Backed by PostgreSQL."
    ),
)

# M1: no CORS middleware. Verified no cross-origin consumer exists — the
# dashboard polls same-origin (/dashboard/data/, /incidents/<id>/approve/)
# and every other consumer (chaos, integration, certify, Sentinel's error
# reporter path) is server-side httpx, which CORS does not govern. The
# v1 wildcard-with-credentials is gone for good; if a browser-facing
# cross-origin consumer ever appears, narrow to that exact origin.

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

app.include_router(telemetry_router)

# v2 task 4.1 — the remediation surface (sentinel's execute_remediation
# POSTs here; production route, not test-gated — see app/remediation.py).
app.include_router(remediation_router)

# M3: fault-injection routes mount only in test mode (OTEL_TEST_MODE=1 or
# TESTING=true) — the production route table carries no /test/* endpoints.
_test_router = create_test_router()
if _test_router is not None:
    app.include_router(_test_router)


@app.get("/", include_in_schema=False)
async def redirect_to_docs():
    return RedirectResponse(url="/docs")


@app.get("/health")
async def health_check():
    return {"status": "healthy"}
