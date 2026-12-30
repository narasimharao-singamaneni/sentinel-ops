# Error Reporting and Observability

How person-api feeds the AIOps loop — and how the loop keeps its trace identity honest end to end. Three concerns, one file each in spirit:

1. **The Sentinel error reporter** — the 5xx-only bridge from a failing request to `POST /api/v1/analyze` on Sentinel (:8001).
2. **OpenTelemetry tracing** — span lifecycle, the 4xx/5xx status marking, and the bounded production fallback.
3. **Structured logging** — request-id propagation and the 8-field JSON request line, both carrying the OTel trace identity.

The full incident path these feed into: [incident-lifecycle.md](../guide/incident-lifecycle.md). Service context: [person-api.md](../services/person-api.md). Design decisions cited by D-number live in [architecture.md](../dev/architecture.md).

```mermaid
graph LR
    REQ[HTTP request] --> MW[person-api middleware stack]
    MW -->|5xx or unhandled exception| ER[SentinelErrorReporterMiddleware]
    ER -->|fire-and-forget POST<br/>/api/v1/analyze + Bearer token| API[aiops-sentinel :8001]
    API -->|_derive_incident| FP[fingerprint + thread_id]
    FP --> GRAPH[LangGraph RCA pipeline]
    GRAPH -->|correlation window + signature| KB[FTS5 runbook retrieval]
```

## The 5xx-only reporting rule

`services/person-api/app/error_reporter.py` opens with the contract as a module docstring:

```python
"""Fire-and-forget Sentinel error reporter (D3 / D4).

Reports requests that complete with a 5xx status, or in which an unhandled
exception occurs, to ``$SENTINEL_URL/api/v1/analyze``. 4xx is never reported.

Guarantees:
- The original response is sent before the reporter awaits Sentinel. For an
  explicit 5xx response the report task is spawned only after the final
  response body message has been sent; for unhandled exceptions a yield is
  inserted before spawning so the error response can go out first.
- The report call uses a 30-second timeout.
- Failures, timeouts, and transport errors are logged and swallowed.
- No retries in v1.
- ``SENTINEL_URL`` unset -> complete no-op with zero outbound connections.
"""
```

Why 5xx-only is a *scope* decision, not an oversight: 4xx is client error — the service worked; reporting every bad request would flood the loop with noise the RCA pipeline cannot act on. The trigger condition in code is a single threshold check in the response wrapper:

```python
        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                info["status"] = message["status"]
            elif (
                message["type"] == "http.response.body"
                and info["status"] is not None
                and info["status"] >= 500
            ):
                info["detail"] = (info["detail"] + (message.get("body") or b""))[:MAX_DETAIL_BYTES]
            await send(message)
```

And the spawn decision at the end of the request, including the exception path and the `SENTINEL_URL` no-op:

```python
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            info["exception"] = exc
            if info["status"] is None:
                info["status"] = 500  # ServerErrorMiddleware surfaces a 500
            raise
        finally:
            status = info["status"]
            if status is not None and status >= 500:
                sentinel_url = settings.SENTINEL_URL
                if sentinel_url:
                    event = _build_event(
                        scope,
                        request_id,
                        status,
                        info["detail"],
                        info["exception"],
                        trace_id,
                        span_id,
                    )
                    if info["exception"] is not None:
                        # Let the error response go out before reporting.
                        await asyncio.sleep(0)
                    _spawn(_report(sentinel_url, event))
```

Two subtleties worth knowing:

- **The reporter sees limiter rejections.** It sits *outside* the concurrency limiter in the stack (see [person-api.md](../services/person-api.md#middleware-stack)), so 503s from a saturated semaphore — responses that never reach any route — are reported with full trace identity. The comment says it plainly:

  ```python
        # The FastAPI instrumentor starts the server span as the outermost
        # layer, so every request has a real OTel trace identity by the time
        # this middleware runs — including requests the concurrency limiter
        # rejects with 503 before they reach any route.
        span_ctx = trace.get_current_span().get_span_context()
        trace_id = f"{span_ctx.trace_id:032x}" if span_ctx.is_valid else None
        span_id = f"{span_ctx.span_id:016x}" if span_ctx.is_valid else None
  ```

- **Fire-and-forget means fire-and-forget.** Reports are `asyncio.create_task` tracked in a `_pending` set (exposed via `get_pending_report_tasks()` for tests); failures are logged as `sentinel_report_failed` JSON and swallowed. No retries. If Sentinel is down, the incident is lost — accepted at reference scale.

## The payload contract

The wire event is built by `_build_event` (`services/person-api/app/error_reporter.py`):

```python
def _build_event(
    scope: Scope,
    request_id: str | None,
    status: int,
    detail_bytes: bytes,
    exception: BaseException | None,
    trace_id: str | None,
    span_id: str | None,
) -> dict:
    if exception is not None:
        detail = f"{type(exception).__name__}: {exception}"
    elif detail_bytes:
        detail = detail_bytes.decode("utf-8", errors="replace")
    else:
        detail = f"HTTP {status}"
    return {
        "service": SERVICE_NAME,
        "method": scope.get("method"),
        "path": scope.get("path"),
        "status_code": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "request_id": request_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "error_detail": detail,
    }
```

| Field | Source | Notes |
|---|---|---|
| `service` | constant `SERVICE_NAME = "person-api"` | Sentinel normalizes empty to `"person-api"` anyway |
| `method`, `path` | ASGI scope | `path` becomes the incident endpoint |
| `status_code` | captured response status | `>= 500` gate |
| `timestamp` | UTC ISO-8601 at build time | malformed on the wire → 400 at Sentinel |
| `request_id` | scope state (from `RequestIdMiddleware`) | correlates logs ↔ incident |
| `trace_id` / `span_id` | live OTel span context, hex-formatted | `null` when no valid span; Sentinel synthesizes if absent |
| `error_detail` | exception `Type: message`, else response body (capped at `MAX_DETAIL_BYTES = 2048`), else `"HTTP <status>"` | the **signature source** — see below |

The receiver declares byte-compatibility. `services/aiops-sentinel/aiops_sentinel/graph/state.py`:

```python
class AnalyzeRequest(BaseModel):
    """POST /api/v1/analyze request — the EXACT field set
    person-api's SentinelErrorReporterMiddleware posts
    (services/person-api/app/error_reporter.py _build_event, verified
    against source). All fields optional: v1's normalizer tolerated missing
    keys (defaults, synthetic trace ids) and v2 keeps that tolerance. The
    compatibility contract is the field set, asserted in test_api_contract
    against the reporter's test fixture. correlate derives
    IncidentEvent.endpoint / .error_signature / .error_type from these
    fields (path -> endpoint; exception name in error_detail -> signature)
    — the state model's richer shape is derived, never posted."""
```

The compatibility contract is pinned by `services/aiops-sentinel/tests/test_api_contract.py`.

## Trace identity: from span to incident

`trace_id` rides the wire and becomes the incident's correlation handle. Sentinel's `_derive_incident` (`services/aiops-sentinel/aiops_sentinel/api.py`) turns the wire event into an `IncidentEvent`; its docstring documents the derivation rules that matter for observability:

```python
def _derive_incident(req: AnalyzeRequest) -> IncidentEvent:
    """AnalyzeRequest -> IncidentEvent — v1's normalizer behavior, kept.

    Timestamp: malformed -> 400 (v1's _validate_iso); absent/blank -> now
    (v1's _to_epoch default). Normalized to UTC (naive -> assume UTC,
    offset-bearing -> convert): incident.timestamp never lands in a
    sentinel TEXT column (store timestamps come from utc_now_text() at
    write time), so no store-format re-serialization is needed. trace_id:
    absent/blank -> synthetic (v1's SYNTHETIC_TRACE_PREFIX — the prefix IS
    the synthetic-origin record). error_detail -> signature + error_type:
    the exception name is the text before the first ':' (absent/blank
    detail, or an empty prefix, -> "unknown"); a FastAPI-style JSON body
    ({"detail": "..."} — every HTTPException 5xx, e.g. the concurrency
    limiter's rejections) is unwrapped BEFORE the split, because the raw
    body's first ':' sits inside {"detail": and would derive the garbage
    signature {"detail", silently defeating RAG recall (the retrieval
    query is built from the signature — certify run 6). raw_log keeps the
    FULL body as honest evidence. ...
```

The chain, end to end:

```mermaid
graph TD
    S[OTel server span<br/>trace_id + span_id] --> L1[structured log line<br/>trace_id/span_id fields]
    S --> ER[reporter event<br/>trace_id/span_id fields]
    ER --> DI[_derive_incident]
    DI --> SIG[error_signature<br/>from error_detail]
    DI --> TRC[trace_id — synthetic-* prefix<br/>marks absent identity]
    SIG --> RAG[retrieval query built from signature]
    TRC --> COR[correlation window vs recent incidents]
```

Why the JSON-body unwrap matters: every `HTTPException` 5xx (including the concurrency limiter's rejections) serializes as `{"detail": "..."}`. Splitting the raw body on `":"` naively would derive the signature `{"detail"` — a string that matches no runbook and silently defeats retrieval. This exact failure mode is why certify run 6 exists.

## OpenTelemetry: configuration and the bounded fallback

`services/person-api/app/otel.py` picks an exporter at startup — in-memory for tests, OTLP/gRPC for production:

```python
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
```

The fallback is a **bounded, loud** in-memory buffer (M6/D6) — `InMemorySpanExporter(max_spans=1024)` with oldest-eviction, attached through the importable `activate_span_fallback(provider)` seam precisely so the zero-mock rule has an honest test entry point. Beyond the cap, a dead collector degrades *visibility*, not memory.

`OtelStatusMiddleware` (`services/person-api/app/otel_middleware.py`) covers the gap the instrumentor leaves: it marks *all* 4xx/5xx responses ERROR on the span, not just unhandled exceptions:

```python
            elif (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
                and state["status"] is not None
                and state["status"] >= 400
            ):
                # The server span is still open at this point (the
                # instrumentor ends it one send-wrapper further out), so
                # marking it here lands on the recorded span.
                span = trace.get_current_span()
                if span.get_span_context().is_valid:
                    span.set_status(
                        trace.Status(
                            trace.StatusCode.ERROR,
                            f"HTTP {state['status']}",
                        )
                    )
```

> Scope note: no OTel collector is required anywhere in the verification path. Tracing works with zero collectors (the reporter reads span *context*, not exported spans), and Sentinel never calls back to a trace backend — the trace id is a correlation string, carried through logs, incidents, and RCA citations.

## Structured logging and request identity

`services/person-api/app/http_middleware.py` — `RequestIdMiddleware` honors an inbound `X-Request-ID` or generates a UUID4, stores it in scope state, and echoes it on every response:

```python
class RequestIdMiddleware:
    """Raw ASGI middleware: set X-Request-ID on the scope + echo it on every response.

    Honors an inbound X-Request-ID header; otherwise generates a UUID4.
    """
```

`StructuredRequestLoggingMiddleware` emits exactly one JSON line per request, with a fixed field set documented in its docstring:

```python
class StructuredRequestLoggingMiddleware:
    """Raw ASGI middleware: one structured JSON log line per request.

    Line shape (exactly these fields):
        {"timestamp", "request_id", "trace_id", "span_id", "method", "path", "status", "duration_ms"}

    trace_id/span_id are captured from the active OTel span while the
    instrumented app is running (at response-start time); null when absent.
    """
```

Separately, `services/person-api/app/core/logging.py` provides `OtelJsonFormatter`, which injects `trace_id`/`span_id` into *every* application log record (null outside request context) — so any log line an operator greps during an incident carries the same identity as the incident row:

```python
    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        ctx = span.get_span_context()

        extra: dict[str, Any] = {
            "trace_id": f"{ctx.trace_id:032x}" if ctx.is_valid and ctx.trace_id else None,
            "span_id": f"{ctx.span_id:016x}" if ctx.is_valid and ctx.span_id else None,
        }
```

## Deliberate scoping

| Choice | Why |
|---|---|
| Report 5xx only | 4xx is client error; the service worked. Noise would drown actionable incidents. |
| Fire-and-forget, no retries | The reporter must never slow or fail the request path; a lost report at localhost scale is accepted. |
| Response-first ordering | The client always gets its error before any reporting I/O happens (`asyncio.sleep(0)` yield on the exception path). |
| Trace id as a string, not a backend link | No collector dependency anywhere in the verification path; the no-mock claim stays scoped without an OTel stack. |
| `SENTINEL_URL` unset = no-op | person-api runs standalone (and in hermetic tests) with zero outbound connections. |
| Bounded fallback exporter | A dead collector must degrade visibility, not memory (M6/D6). |

## Where to learn more

| Topic | Doc |
|---|---|
| Middleware stack, limiter, remediation | [person-api.md](../services/person-api.md) |
| What Sentinel does with the report | [incident-lifecycle.md](../guide/incident-lifecycle.md) |
| RCA pipeline consuming the signature | [rca-pipeline.md](rca-pipeline.md) |
| Repo-level decisions (D3/D4, M6/D6) | [architecture.md](../dev/architecture.md) |