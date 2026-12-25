"""Chaos harness tests — scenario claims corroborated by real telemetry.

The harness declares ``expected_signals`` per scenario: expected signals
keyed to the scenario's observable outcome — a declaration contract, NOT
harness-detected telemetry (the harness observes no spans itself). These
tests close the loop: every scenario runs against the instrumented app
with the real InMemorySpanExporter, and the assertions verify the
declarations against the exported spans — status codes, ERROR marking,
and duration evidence for the observed path. A claim the telemetry
contradicts fails the suite (see TestCorroborationHelper).

Positive (+v): the scenario's fault path produces the claimed outcome,
and the exporter corroborates it.
Negative (-v): the system recovers after the scenario subsides.
"""

import asyncio
import os

import httpx
import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from harness import (
    scenario_db_latency,
    scenario_db_timeout,
    scenario_dependency_timeout,
    scenario_pool_exhaustion,
    scenario_retry_storm,
    scenario_slow_unindexed_search,
    scenario_cache_staleness,
)


# ---------------------------------------------------------------------------
# Corroboration helpers — declared claims vs exported telemetry (D3)
# ---------------------------------------------------------------------------

# Error-family declaration tokens: an outcome with a 5xx must declare one
# of these; a clean path must never declare one. The taxonomy is the
# harness's existing one — no new signals are introduced here.
_ERROR_FAMILY_SIGNALS = {"span.error_503", "span.timeout", "span.timeout_504"}


def _server_spans(exporter: InMemorySpanExporter) -> list:
    """Finished SERVER spans from the real exporter (instrumented requests)."""
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def _served_status(span) -> int | None:
    """The HTTP status the app really served on this span."""
    return span.attributes.get("http.status_code")


def _duration_s(span) -> float:
    """Span duration in seconds."""
    return (span.end_time - span.start_time) / 1e9


def assert_outcome_corroborated(result: dict, exporter: InMemorySpanExporter) -> None:
    """Assert the exported spans corroborate the scenario's claimed outcome
    and that the declared ``expected_signals`` match that reality. Fails
    whenever claim and telemetry disagree — including a claim of codes the
    app never served (the falsified-claim guarantee, exercised directly in
    TestCorroborationHelper)."""
    spans = _server_spans(exporter)
    served = [c for c in (_served_status(s) for s in spans) if c is not None]

    # (1) Every code the scenario claims was really served: each appears
    #     on an exported span's http.status_code attribute.
    for code in result["status_codes"]:
        assert code in served, (
            f"scenario claims HTTP {code} but no exported span carries it "
            f"(exporter served {sorted(served)})"
        )

    # (2) Every 5xx the app served left an ERROR-marked span (the
    #     OtelStatusMiddleware contract) — error outcomes leave error
    #     telemetry, not silent spans.
    for span in spans:
        code = _served_status(span)
        if code is not None and code >= 500:
            assert span.status.status_code == StatusCode.ERROR, (
                f"span serving HTTP {code} is not ERROR-marked "
                f"(status {span.status.status_code})"
            )

    # (3) The declared signals match the observed path: an outcome with a
    #     5xx declares an error/timeout-family signal; a clean outcome
    #     never declares one.
    signals = set(result["expected_signals"])
    has_5xx = any(code >= 500 for code in result["status_codes"])
    if has_5xx:
        assert _ERROR_FAMILY_SIGNALS & signals, (
            f"5xx outcome declared no error-family signal: "
            f"{result['expected_signals']}"
        )
    else:
        assert not (_ERROR_FAMILY_SIGNALS & signals), (
            f"clean outcome declared an error-family signal: "
            f"{result['expected_signals']}"
        )


# ---------------------------------------------------------------------------
# Scenario 1: DB Latency
# ---------------------------------------------------------------------------

class TestDbLatency:
    """+v: Delay endpoint works and the exporter carries the high-duration
    span the scenario declares. -v: System recovers after the delay subsides."""

    async def test_db_latency_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """+v: The 200 path declares span.high_duration, and the exported
        /test/delay span carries the duration evidence for it."""
        result = await scenario_db_latency(client, delay=1.5)

        assert result["scenario"] == "db_latency"
        assert result["success"] is True, result["message"]
        assert result["status_codes"] == [200]
        assert result["expected_signals"] == ["span.high_duration"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # Duration evidence: the declared high-duration signal is keyed to
        # a span that really took >= the injected delay (sleep(1.5) inside
        # the route; small tolerance for wall-clock span timing).
        delay_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/test/delay"
        ]
        assert len(delay_spans) == 1, [s.name for s in delay_spans]
        assert _served_status(delay_spans[0]) == 200
        assert _duration_s(delay_spans[0]) >= 1.45, (
            f"declared span.high_duration but the span took "
            f"{_duration_s(delay_spans[0]):.2f}s (< the 1.5s delay)"
        )

    async def test_db_latency_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """-v: System recovers — the post-delay health check really served
        a clean 200 (the exporter corroborates)."""
        await scenario_db_latency(client, delay=1.0)

        # After delay subsides, normal health check should work
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"

        health_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/health"
        ]
        assert len(health_spans) == 1, [s.name for s in health_spans]
        assert _served_status(health_spans[0]) == 200
        assert health_spans[0].status.status_code != StatusCode.ERROR


# ---------------------------------------------------------------------------
# Scenario 2: Pool Exhaustion
# ---------------------------------------------------------------------------

class TestPoolExhaustion:
    """+v: Concurrent flood triggers 503s that the exporter corroborates.
    -v: System recovers — normal requests succeed after the flood subsides."""

    async def test_pool_exhaustion_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """+v: The flood's 503s are real exported spans, ERROR-marked, and
        the declared span.error_503 matches that outcome."""
        result = await scenario_pool_exhaustion(client)

        assert result["scenario"] == "pool_exhaustion"
        assert result["success"] is True, result["message"]
        assert 503 in result["status_codes"], f"Expected 503 in {result['status_codes']}"
        assert result["expected_signals"] == ["span.error_503"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # Count match: every 503 the scenario claims is one exported span.
        served_503 = [
            s for s in _server_spans(in_memory_exporter)
            if _served_status(s) == 503
        ]
        assert len(served_503) == result["status_codes"].count(503)

    async def test_pool_exhaustion_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """-v: System recovers after pool exhaustion subsides — the recovery
        requests really served clean 2xx (exporter corroborates)."""
        await scenario_pool_exhaustion(client)

        # Give the semaphore a moment to drain
        await asyncio.sleep(0.5)

        # Normal request should succeed
        resp = await client.post(
            "/api/v1/active/workers",
            json={"name": "recovery_worker", "status": "active"},
        )
        assert resp.status_code == 201

        # List should work
        resp = await client.get("/api/v1/active/workers")
        assert resp.status_code == 200

        recovery_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
        ]
        assert sorted(_served_status(s) for s in recovery_spans) == [200, 201]
        assert all(s.status.status_code != StatusCode.ERROR for s in recovery_spans)


# ---------------------------------------------------------------------------
# Scenario 3: Slow Unindexed Search
# ---------------------------------------------------------------------------

class TestSlowUnindexedSearch:
    """+v: Large dataset query returns results and the exporter corroborates
    the scan. -v: System recovers — normal query succeeds."""

    async def test_slow_unindexed_search_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """+v: Slow unindexed search returns large result set; the declared
        span.slow_query matches the observed 200 path, and the exporter
        corroborates the scan (200 seeded creations + the list request)."""
        result = await scenario_slow_unindexed_search(client)

        assert result["scenario"] == "slow_unindexed_search"
        assert result["success"] is True, result["message"]
        assert result["status_codes"] == [200]
        assert "slow" in result["message"].lower() or "200" in result["message"]
        assert result["expected_signals"] == ["span.slow_query"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # The large scan really happened: the list request is an exported
        # span that served 200, and the 200 seeded workers each left a
        # 201 creation span (the table is cleared per test, so success
        # requires exactly these 200 creations).
        list_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
            and s.attributes.get("http.method") == "GET"
        ]
        assert len(list_spans) == 1, [s.name for s in list_spans]
        assert _served_status(list_spans[0]) == 200

        created_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
            and s.attributes.get("http.method") == "POST"
            and _served_status(s) == 201
        ]
        assert len(created_spans) == 200, len(created_spans)

    async def test_slow_unindexed_search_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """-v: System recovers — the scenario's large scan and the recovery
        small query both really served clean 200s (exporter corroborates)."""
        await scenario_slow_unindexed_search(client)

        # Small query should still work
        resp = await client.get("/api/v1/active/workers?limit=1")
        assert resp.status_code == 200

        get_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
            and s.attributes.get("http.method") == "GET"
        ]
        # The scenario's large scan + the recovery small query.
        assert len(get_spans) == 2, len(get_spans)
        assert all(
            _served_status(s) == 200 and s.status.status_code != StatusCode.ERROR
            for s in get_spans
        )


# ---------------------------------------------------------------------------
# Scenario 4: Cache Staleness
# ---------------------------------------------------------------------------

class TestCacheStaleness:
    """+v: Direct DB mutation bypasses the cache — the API serves the stale
    cached value while the database holds the mutation. -v: API-driven
    invalidation returns fresh data. The no-mutation path pins the
    fresh-data fact at the data level (the harness's stale heuristic fires
    on an unchanged name — see the test's note)."""

    async def test_cache_staleness_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter, db_session: AsyncSession):
        """+v, no mutation: with no direct DB mutation nothing diverges —
        the fresh-data claim holds: the database holds the scenario's
        worker under its original name and the API serves exactly that
        name. Replaces the old tautology — an assertion that ``success``
        was True or False, which could not fail; every assertion here can
        fail.

        Note: the harness's ``is_stale`` heuristic (name unchanged =>
        stale) also fires on the no-mutation path — it cannot tell fresh
        from stale data without a mutation to compare against. This test
        pins the DATA-level fact (API == database), not the heuristic's
        label.
        """
        result = await scenario_cache_staleness(client)

        assert result["scenario"] == "cache_staleness"
        assert result["status_codes"] == [200], result["message"]

        # Fresh data, failable: the database holds exactly the original
        # name (no 'mutated_via_db' row — nothing was mutated), and the
        # API serves that same name. A divergent row or response fails.
        rows = (
            await db_session.execute(
                text("SELECT id, name FROM workers WHERE name IN ('cache_victim', 'mutated_via_db')")
            )
        ).all()
        assert [row[1] for row in rows] == ["cache_victim"], rows
        resp = await client.get(f"/api/v1/active/workers/{rows[0][0]}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "cache_victim"

        # Exporter corroboration: create + the scenario's two reads + the
        # verification read above all reached the instrumented app with
        # their claimed codes.
        assert_outcome_corroborated(result, in_memory_exporter)
        codes = sorted(
            c for c in (_served_status(s) for s in _server_spans(in_memory_exporter))
            if c is not None
        )
        assert codes == [200, 200, 200, 201], codes

    async def test_cache_staleness_with_db_mutation(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter, db_session: AsyncSession):
        """+v: With a committed direct DB mutation, the staleness path
        reports success with a stale message — and the database really
        holds the mutation the API's cache never saw."""
        result = await scenario_cache_staleness(client, db_session=db_session)

        assert result["scenario"] == "cache_staleness"
        # With DB mutation, staleness should be detected
        assert result["success"] is True, result["message"]
        assert "stale" in result["message"].lower()
        assert result["expected_signals"] == ["cache.stale_read"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # Failable fact: the mutation really committed — the database
        # holds 'mutated_via_db' while the API's final read served 200
        # from the stale cache.
        rows = (
            await db_session.execute(
                text("SELECT name FROM workers WHERE name IN ('cache_victim', 'mutated_via_db')")
            )
        ).all()
        assert [row[0] for row in rows] == ["mutated_via_db"], rows

        codes = sorted(
            c for c in (_served_status(s) for s in _server_spans(in_memory_exporter))
            if c is not None
        )
        assert codes == [200, 200, 201], codes

    async def test_cache_staleness_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter, db_session: AsyncSession):
        """-v: After cache invalidation (via update), fresh data is
        returned — and the exporter corroborates the clean 2xx path."""
        # Create and cache a worker
        resp = await client.post(
            "/api/v1/active/workers",
            json={"name": "staleness_test", "status": "active"},
        )
        assert resp.status_code == 201
        worker_id = resp.json()["id"]

        # Read to cache it
        await client.get(f"/api/v1/active/workers/{worker_id}")

        # Update via API (this invalidates cache)
        resp = await client.put(
            f"/api/v1/active/workers/{worker_id}",
            json={"name": "updated_name"},
        )
        assert resp.status_code == 200

        # Now read — should see updated name, not stale
        resp = await client.get(f"/api/v1/active/workers/{worker_id}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "updated_name"

        # Exporter corroboration: create + read + update + reread served
        # their claimed codes, none ERROR-marked.
        codes = sorted(
            c for c in (_served_status(s) for s in _server_spans(in_memory_exporter))
            if c is not None
        )
        assert codes == [200, 200, 200, 201], codes
        assert all(s.status.status_code != StatusCode.ERROR for s in _server_spans(in_memory_exporter))


# ---------------------------------------------------------------------------
# Scenario 5: Retry Storm
# ---------------------------------------------------------------------------

class TestRetryStorm:
    """+v: 20 simultaneous requests trigger 503s the exporter corroborates.
    -v: System recovers — normal requests succeed after the storm."""

    async def test_retry_storm_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """+v: Retry storm triggers 503 responses; every claimed 503 is an
        exported, ERROR-marked span and the declared span.error_503
        matches that outcome."""
        result = await scenario_retry_storm(client)

        assert result["scenario"] == "retry_storm"
        assert result["success"] is True, result["message"]
        assert any(code == 503 for code in result["status_codes"]), f"Expected 503 in {result['status_codes']}"
        assert result["expected_signals"] == ["span.error_503"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # Count match + ERROR marking: every claimed 503 is one exported,
        # ERROR-marked span (replaces the bare ``len(error_spans) > 0``).
        served_503 = [
            s for s in _server_spans(in_memory_exporter)
            if _served_status(s) == 503
        ]
        assert len(served_503) == result["status_codes"].count(503)
        assert all(s.status.status_code == StatusCode.ERROR for s in served_503)

    async def test_retry_storm_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """-v: System recovers after retry storm subsides — both recovery
        requests really served clean 200s (exporter corroborates)."""
        await scenario_retry_storm(client)

        # Give semaphore time to drain
        await asyncio.sleep(0.5)

        # Normal requests should succeed
        resp = await client.get("/health")
        assert resp.status_code == 200

        resp = await client.get("/api/v1/active/workers?limit=1")
        assert resp.status_code == 200

        health_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/health"
        ]
        assert len(health_spans) == 1 and _served_status(health_spans[0]) == 200
        list_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
            and s.attributes.get("http.method") == "GET"
        ]
        assert len(list_spans) == 1 and _served_status(list_spans[0]) == 200
        assert all(
            s.status.status_code != StatusCode.ERROR
            for s in health_spans + list_spans
        )


# ---------------------------------------------------------------------------
# Scenario 6: Dependency Timeout
# ---------------------------------------------------------------------------

class TestDependencyTimeout:
    """+v: Downstream timeout triggers 503/504 with duration evidence the
    exporter corroborates. -v: System recovers — normal requests succeed."""

    async def test_dependency_timeout_positive(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """+v: Dependency timeout triggers 503/504 responses; the declared
        span.timeout matches that outcome, and the 5xx spans carry the
        duration evidence (the semaphore's 3s acquisition timeout)."""
        result = await scenario_dependency_timeout(client)

        assert result["scenario"] == "dependency_timeout"
        assert result["success"] is True, result["message"]
        assert any(code in (503, 504) for code in result["status_codes"]), f"Expected 503/504 in {result['status_codes']}"
        assert result["expected_signals"] == ["span.timeout"]
        assert_outcome_corroborated(result, in_memory_exporter)

        # Count match: every claimed 5xx is one exported span...
        timeout_spans = [
            s for s in _server_spans(in_memory_exporter)
            if _served_status(s) in (503, 504)
        ]
        assert len(timeout_spans) == sum(
            result["status_codes"].count(code) for code in (503, 504)
        )
        # ...and duration evidence: the 5xx comes from the semaphore's
        # 3.0s acquisition timeout (SEMAPHORE_TIMEOUT) — those spans
        # really waited that long (tolerance for wall-clock timing).
        assert all(_duration_s(s) >= 2.9 for s in timeout_spans), [
            f"{_served_status(s)}:{_duration_s(s):.2f}s" for s in timeout_spans
        ]

    async def test_dependency_timeout_negative(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """-v: System recovers after dependency timeout subsides — both
        recovery requests really served clean 200s (exporter corroborates)."""
        await scenario_dependency_timeout(client)

        # Give semaphore time to fully drain (delay requests complete)
        await asyncio.sleep(6.0)

        # Normal requests should succeed
        resp = await client.get("/health")
        assert resp.status_code == 200

        resp = await client.get("/api/v1/active/workers?limit=1")
        assert resp.status_code == 200

        health_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/health"
        ]
        assert len(health_spans) == 1 and _served_status(health_spans[0]) == 200
        list_spans = [
            s for s in _server_spans(in_memory_exporter)
            if s.attributes.get("http.route") == "/api/v1/active/workers"
            and s.attributes.get("http.method") == "GET"
        ]
        assert len(list_spans) == 1 and _served_status(list_spans[0]) == 200
        assert all(
            s.status.status_code != StatusCode.ERROR
            for s in health_spans + list_spans
        )


# ---------------------------------------------------------------------------
# Scenario 7: Real DB Timeout (live person-api + real PostgreSQL)
# ---------------------------------------------------------------------------

LIVE_PERSON_API = os.getenv("CHAOS_LIVE_PERSON_API", "http://127.0.0.1:8002")


@pytest.fixture
async def live_base_url():
    """Base URL of a live person-api backed by PostgreSQL, or skip.

    Preflight (not a mock): a real GET /health plus a real
    /test/db-delay?delay=0.1 probe — only a PostgreSQL-backed instance
    answers the probe with 200 (SQLite answers 503 'engine unsupported').
    """
    async with httpx.AsyncClient(timeout=5.0) as probe_client:
        try:
            health = await probe_client.get(f"{LIVE_PERSON_API}/health")
            probe = await probe_client.get(f"{LIVE_PERSON_API}/test/db-delay?delay=0.1")
        except httpx.RequestError as exc:
            pytest.skip(
                f"live person-api unreachable at {LIVE_PERSON_API} "
                f"({type(exc).__name__}); scenario_db_timeout requires a live "
                f"person-api + PostgreSQL"
            )

    if health.status_code != 200:
        pytest.skip(f"live person-api at {LIVE_PERSON_API} unhealthy (health {health.status_code})")
    if probe.status_code != 200:
        pytest.skip(
            f"live person-api at {LIVE_PERSON_API} is not backed by PostgreSQL "
            f"(db-delay probe {probe.status_code})"
        )
    return LIVE_PERSON_API


class TestDbTimeoutLive:
    """Scenario 7 against a live person-api on real PostgreSQL (gated)."""

    async def test_db_timeout_504_and_no_concurrency_leak(self, live_base_url: str):
        """+v: delay above DB_QUERY_TIMEOUT -> real 504 + declared timeout
        signal; pool drains to 0."""
        async with httpx.AsyncClient(base_url=live_base_url, timeout=20.0) as client:
            result = await scenario_db_timeout(client, delay=5.0)

        assert result["scenario"] == "db_timeout"
        assert result["success"] is True, result["message"]
        assert result["status_codes"] == [504], f"Expected a real 504, got {result}"
        # The declaration matches the observed path: the real 504 — real
        # telemetry, a live HTTP response from the live service — declares
        # the timeout-family signal. The live app is a separate process, so
        # its spans are not inspectable from here; the real 504 itself and
        # the pool-drain check below are the corroborating telemetry.
        assert result["expected_signals"] == ["span.timeout_504"], result["expected_signals"]

        # After the 504 drains, the live pool telemetry shows no leak on the
        # timeout path: concurrency in-use back to 0.
        async with httpx.AsyncClient(base_url=live_base_url, timeout=10.0) as client:
            for _ in range(10):
                pool = (await client.get("/api/v1/telemetry/pool")).json()
                if pool["concurrency_in_use"] == 0:
                    break
                await asyncio.sleep(0.5)
        assert pool["concurrency_in_use"] == 0, f"concurrency leak after 504: {pool}"

    async def test_db_delay_under_timeout_control_returns_200(self, live_base_url: str):
        """-v control: delay under the DB timeout -> 200, no 504, and the
        clean path declares no signal."""
        async with httpx.AsyncClient(base_url=live_base_url, timeout=20.0) as client:
            result = await scenario_db_timeout(client, delay=0.3)

        assert result["scenario"] == "db_timeout"
        assert result["success"] is True, result["message"]
        assert result["status_codes"] == [200], f"Expected 200 control, got {result}"
        assert result["expected_signals"] == [], result["expected_signals"]


# ---------------------------------------------------------------------------
# The de-tautologized guarantee (D3): claims verify telemetry, not
# harness literals against themselves.
# ---------------------------------------------------------------------------

class TestCorroborationHelper:
    """Exercises the corroboration contract directly: a claim the exported
    telemetry contradicts fails — the spec's falsified-claim scenario."""

    async def test_falsified_503_claim_fails(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """A scenario claiming a 503 the app did not produce fails: the
        exporter holds only the clean 200 the app really served."""
        resp = await client.get("/health")
        assert resp.status_code == 200  # the app served 200 — nothing else

        falsified = {
            "scenario": "pool_exhaustion",
            "success": True,
            "status_codes": [503],  # claimed outcome the telemetry contradicts
            "expected_signals": ["span.error_503"],
            "message": "falsified: claims a 503 the app never served",
        }
        with pytest.raises(AssertionError):
            assert_outcome_corroborated(falsified, in_memory_exporter)

    async def test_truthful_claim_passes(self, client: AsyncClient, in_memory_exporter: InMemorySpanExporter):
        """The control: the same telemetry corroborates the truthful claim
        (200 really served, clean path declares no error-family signal)."""
        resp = await client.get("/health")
        assert resp.status_code == 200

        truthful = {
            "scenario": "health_probe",
            "success": True,
            "status_codes": [200],
            "expected_signals": [],
            "message": "clean path",
        }
        assert_outcome_corroborated(truthful, in_memory_exporter)  # must not raise
