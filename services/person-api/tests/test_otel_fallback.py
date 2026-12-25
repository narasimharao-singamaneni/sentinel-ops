"""M6 (sentinel-ops-v10 D6): the production span fallback is bounded and loud.

The old production fallback shared the module-level ``_test_exporter`` —
an unbounded deque — and its comment claimed OTLP-unreachable handling
that can never trigger (OTLPSpanExporter construction never fails; gRPC
resolves lazily). ``activate_span_fallback`` is the public seam: a
dedicated ``InMemorySpanExporter(max_spans=_FALLBACK_MAX_SPANS)`` plus a
warning naming the fallback.

Zero-mock: a fresh TracerProvider and the public seam only — nothing is
patched, no privates are exercised. The bounded-retention test also pins
the non-sharing property structurally: had the fallback kept sharing the
unbounded test exporter, producing cap+200 spans would retain all of
them and the assertion would fail. caplog captures the warning (D6's
named verification channel).
"""
import logging

from opentelemetry.sdk.trace import TracerProvider

from app import otel


class TestActivateSpanFallback:
    def test_warning_names_the_fallback_and_the_cap(self, caplog):
        provider = TracerProvider()
        with caplog.at_level(logging.WARNING):
            exporter = otel.activate_span_fallback(provider)
        assert exporter is not None
        provider.shutdown()

        messages = [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING
        ]
        assert any(
            "fallback" in m and str(otel._FALLBACK_MAX_SPANS) in m
            for m in messages
        ), f"warning naming the fallback + cap not found in {messages}"

    def test_retention_bounded_and_oldest_evicted(self):
        provider = TracerProvider()
        exporter = otel.activate_span_fallback(provider)

        total = otel._FALLBACK_MAX_SPANS + 200
        tracer = provider.get_tracer("m6-fallback-test")
        for i in range(total):
            span = tracer.start_span(f"fallback-{i}")
            span.end()

        # Deterministic drain: shutdown exports everything the queue holds
        # and joins the worker — no dependence on the batch schedule delay.
        provider.shutdown()

        spans = exporter.get_finished_spans()
        assert len(spans) <= otel._FALLBACK_MAX_SPANS
        names = [s.name for s in spans]
        # The retained window is exactly the newest len(spans) spans — the
        # oldest fell off the bounded deque first, in order.
        assert names == [
            f"fallback-{i}" for i in range(total - len(names), total)
        ]