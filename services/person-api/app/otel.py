import logging
import os

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

logger = logging.getLogger(__name__)

_test_exporter = InMemorySpanExporter()
_provider = None

# M6 (sentinel-ops-v10 D6): bound for the production fallback's buffer.
# The fallback must never become an unbounded in-process sink — beyond the
# cap the oldest spans are evicted (deque semantics), so a long-running
# service with a dead OTLP collector degrades visibility, not memory.
_FALLBACK_MAX_SPANS = 1024


def is_test_mode() -> bool:
    """The single test-mode gate (M3).

    Fault-injection routes (/test/*) and get_test_exporter() exist only
    when this returns True; the production route table carries no
    fault-injection endpoints. One switch, one definition — configure_tracer,
    the test router factory, and get_test_exporter all read it here.
    """
    return os.getenv("OTEL_TEST_MODE") == "1" or os.getenv("TESTING") == "true"


def configure_tracer() -> TracerProvider:
    """Configure the tracer provider (idempotent — safe to call multiple times).

    In test mode (OTEL_TEST_MODE=1 or TESTING=true), uses InMemorySpanExporter
    with SimpleSpanProcessor so spans are immediately available for test assertions.
    In production, uses OTLP exporter with BatchSpanProcessor.
    """
    global _provider

    if _provider is not None:
        return _provider

    is_test = is_test_mode()

    _provider = TracerProvider()

    if is_test:
        # SimpleSpanProcessor exports synchronously — spans are available immediately
        _provider.add_span_processor(SimpleSpanProcessor(_test_exporter))
    else:
        otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "localhost:4317")
        try:
            exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
            _provider.add_span_processor(BatchSpanProcessor(exporter))
        except Exception:
            # M6 (sentinel-ops-v10 D6): DEFENSIVE branch — the old comment
            # claimed "OTLP is unreachable at startup", but OTLPSpanExporter
            # construction never fails on any endpoint value (gRPC resolves
            # lazily, verified empirically); unreachability surfaces at
            # export time, not here. What this catches is OTLP setup
            # failure. The fallback is now a bounded, dedicated exporter
            # (not the unbounded test one), activated through the public
            # seam below, which warns.
            activate_span_fallback(_provider)

    trace.set_tracer_provider(_provider)
    return _provider


def activate_span_fallback(provider: TracerProvider) -> InMemorySpanExporter:
    """Attach the bounded in-memory fallback exporter to ``provider`` (M6/D6).

    Public seam on purpose: configure_tracer's except branch cannot be
    reached through configuration (OTLPSpanExporter construction never
    fails — gRPC resolves lazily), so the zero-mock rule's only honest
    entry point is an importable function taking the provider. It builds
    its OWN ``InMemorySpanExporter(max_spans=_FALLBACK_MAX_SPANS)`` —
    ``_test_exporter`` stays untouched, because test-mode capture must
    stay unbounded (tests assert on every span they produce) while the
    production fallback must stay bounded (oldest spans evict beyond the
    cap). Returns the exporter so callers (and tests) can inspect what
    was attached without reaching into processor privates.
    """
    logger.warning(
        "span export fallback activated: OTLP setup failed — spans buffer "
        "in memory, bounded to %d spans (oldest evicted beyond the cap) "
        "and are NOT exported",
        _FALLBACK_MAX_SPANS,
    )
    exporter = InMemorySpanExporter(max_spans=_FALLBACK_MAX_SPANS)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return exporter


def get_test_exporter() -> InMemorySpanExporter:
    """Return the in-memory exporter for test assertions.

    Gated by the same switch as the /test/* routes (is_test_mode) — not a
    second one: outside test mode the exporter is a test artifact and must
    not be reachable from production code paths.
    """
    if not is_test_mode():
        raise RuntimeError(
            "get_test_exporter() is test-mode only (set OTEL_TEST_MODE=1 "
            "or TESTING=true)"
        )
    return _test_exporter
