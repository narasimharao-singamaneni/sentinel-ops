"""Tests for OpenWindow Incident Ingestion Endpoint & 10-Min Idempotency Guard."""

import json
import threading
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone
from openwindow.incidents.models import DuplicateHit, Incident

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    """Return Django test client configured for the incident API."""
    from django.test import Client

    return Client()


def json_post(client, path, payload):
    """Post JSON payload using data= + content_type to avoid Django test client json= quirks."""
    return client.post(path, data=json.dumps(payload), content_type="application/json")


VALID_PAYLOAD = {
    "root_cause": "database connection pool exhausted",
    "confidence": 0.92,
    "target_resource": "person-api-db-pool",
    "citations": [{"trace_id": "trace-abc", "span_id": "span-1", "snippet": "Pool exhausted"}],
    "dry_run_payload": {"action": "reset_pool"},
}


class TestIngestIncidentPositive:
    """+v: Valid RCA ingestion creates a new incident."""

    def test_ingest_creates_new_incident(self, client):
        """+v: A valid RCA payload creates an incident with status NEW."""
        response = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        assert response.status_code == 201

        body = response.json()
        assert body["status"] == "NEW"
        assert body["root_cause"] == "database connection pool exhausted"
        assert body["target_resource"] == "person-api-db-pool"
        assert body["confidence"] == 0.92
        assert body["id"] is not None
        assert body["citations"] == VALID_PAYLOAD["citations"]
        assert body["dry_run_payload"] == VALID_PAYLOAD["dry_run_payload"]

        # Verify persisted
        incident = Incident.objects.get(pk=body["id"])
        assert incident.status == Incident.Status.NEW

    def test_ingest_minimal_valid_payload(self, client):
        """+v: A minimal payload (required fields only) succeeds."""
        minimal = {
            "root_cause": "cache miss",
            "confidence": 0.75,
            "target_resource": "redis-primary",
        }
        response = json_post(client, "/api/v1/incidents", minimal)
        assert response.status_code == 201
        assert response.json()["status"] == "NEW"

    def test_ingest_absorbs_duplicate_with_ledger_hit(self, client):
        """+v (v6 D2): a duplicate within 10 min returns the EXISTING id with
        duplicate: true — never a phantom lifecycle status — and appends
        exactly one DuplicateHit ledger row; no marker incident row."""
        # First request creates the incident
        r1 = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        assert r1.status_code == 201
        assert r1.json()["status"] == "NEW"
        first_id = r1.json()["id"]

        # Second request with same key should be flagged as duplicate
        r2 = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        assert r2.status_code == 201
        body = r2.json()
        assert body["duplicate"] is True
        assert body["id"] == first_id
        assert "status" not in body  # v6: the phantom DUPLICATE_IGNORED is gone
        assert "Duplicate incident already tracked" in body["message"]

        # The absorption is RECORDED, never materialized: one ledger row
        # referencing the original, and no marker incident row.
        assert Incident.objects.count() == 1
        hits = list(DuplicateHit.objects.all())
        assert len(hits) == 1
        assert hits[0].incident_id == first_id

    def test_two_absorptions_show_duplicates_two(self, client):
        """+v (v6 D2 / spec): two absorptions of one incident show
        duplicates 2 — the ledger's row count — while the incident table
        still holds exactly one incident for that evidence."""
        r1 = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        first_id = r1.json()["id"]

        for _ in range(2):
            r = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
            assert r.status_code == 201
            assert r.json()["duplicate"] is True
            assert r.json()["id"] == first_id

        data = json.loads(
            Client().get("/dashboard/data/").content.decode()
        )
        assert data["counts"]["duplicate"] == 2
        assert data["counts"]["total"] == 1
        assert Incident.objects.count() == 1
        assert DuplicateHit.objects.count() == 2


class TestIngestIncidentIdempotencyWindow:
    """+v: Idempotency guard respects the 10-minute window."""

    def test_older_incident_not_duplicate(self, client):
        """+v: Same key but created >10 min ago is NOT a duplicate; creates a new incident."""
        # Create an incident then backdate its created_at (auto_now_add ignores explicit values)
        old = Incident.objects.create(
            root_cause=VALID_PAYLOAD["root_cause"],
            confidence=VALID_PAYLOAD["confidence"],
            target_resource=VALID_PAYLOAD["target_resource"],
            status=Incident.Status.NEW,
        )
        old_time = timezone.now() - timedelta(minutes=11)
        Incident.objects.filter(pk=old.pk).update(created_at=old_time)
        old.refresh_from_db()

        # Ingest again — should create a NEW incident, not flag as duplicate
        response = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "NEW"
        assert body["id"] != old.id

        # Now two incidents exist
        assert Incident.objects.count() == 2

    def test_different_target_resource_not_duplicate(self, client):
        """+v: Same root_cause but different target_resource creates a new incident."""
        first = {
            "root_cause": "cache miss",
            "confidence": 0.8,
            "target_resource": "redis-primary",
        }
        second = {
            "root_cause": "cache miss",
            "confidence": 0.8,
            "target_resource": "redis-replica",
        }
        r1 = json_post(client, "/api/v1/incidents", first)
        assert r1.status_code == 201
        assert r1.json()["status"] == "NEW"

        r2 = json_post(client, "/api/v1/incidents", second)
        assert r2.status_code == 201
        assert r2.json()["status"] == "NEW"

        assert Incident.objects.count() == 2

    def test_long_root_cause_ingests_and_dedups(self, client):
        """+v (v6 D5): root_cause stays an unbounded TextField — a long
        (multi-KB) RCA ingests cleanly on every engine (with the dropped
        (root_cause, target_resource) btree index, Postgres's value-size
        limit can no longer be hit) — and the dedup guard still resolves
        the match by equality over the target+window-narrowed rows."""
        long_rc = "database query timeout on pg_sleep — " * 200  # ~7 KB
        payload = dict(VALID_PAYLOAD)
        payload["root_cause"] = long_rc

        r1 = json_post(client, "/api/v1/incidents", payload)
        assert r1.status_code == 201
        assert r1.json()["duplicate"] is False

        r2 = json_post(client, "/api/v1/incidents", payload)
        assert r2.status_code == 201
        assert r2.json()["duplicate"] is True
        assert r2.json()["id"] == r1.json()["id"]

        assert Incident.objects.count() == 1
        assert DuplicateHit.objects.count() == 1


class TestIngestIncidentValidationErrors:
    """-v: Malformed requests return HTTP 400."""

    def test_missing_root_cause_returns_400(self, client):
        """-v: Missing root_cause returns HTTP 400."""
        payload = {
            "confidence": 0.5,
            "target_resource": "resource",
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "root_cause" in response.json()["detail"]

    def test_empty_root_cause_returns_400(self, client):
        """-v: Empty string root_cause returns HTTP 400."""
        payload = {
            "root_cause": "",
            "confidence": 0.5,
            "target_resource": "resource",
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400

    def test_missing_confidence_returns_400(self, client):
        """-v: Missing confidence returns HTTP 400."""
        payload = {
            "root_cause": "some error",
            "target_resource": "resource",
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "confidence" in response.json()["detail"]

    def test_confidence_above_one_returns_400(self, client):
        """-v: Confidence > 1.0 returns HTTP 400."""
        payload = {
            "root_cause": "some error",
            "confidence": 1.5,
            "target_resource": "resource",
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "confidence" in response.json()["detail"]

    def test_confidence_below_zero_returns_400(self, client):
        """-v: Confidence < 0.0 returns HTTP 400."""
        payload = {
            "root_cause": "some error",
            "confidence": -0.1,
            "target_resource": "resource",
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "confidence" in response.json()["detail"]

    def test_missing_target_resource_returns_400(self, client):
        """-v: Missing target_resource returns HTTP 400."""
        payload = {
            "root_cause": "some error",
            "confidence": 0.5,
        }
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "target_resource" in response.json()["detail"]

    def test_empty_body_returns_400(self, client):
        """-v: Empty JSON body returns HTTP 400."""
        response = json_post(client, "/api/v1/incidents", {})
        assert response.status_code == 400


class TestIngestLengthValidation:
    """sentinel-ops-v6 Task 3.1 (D4): over-length fields -> 400 naming the
    field, never a 500 — the limits are read from the model's own field
    metadata, so view and schema cannot diverge. On Postgres the schema
    limit would otherwise raise an unhandled truncation error at INSERT."""

    def test_overlength_target_resource_returns_400(self, client):
        """-v: A 256-char target_resource (max_length 255) -> 400 naming
        the field; no row written."""
        payload = dict(VALID_PAYLOAD)
        payload["target_resource"] = "t" * 256
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "target_resource" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_overlength_policy_mode_returns_400(self, client):
        """-v: A 21-char policy_mode (max_length 20) -> 400 naming the
        field; no row written."""
        payload = dict(VALID_PAYLOAD)
        payload["policy_mode"] = "m" * 21
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "policy_mode" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_at_limit_values_ingest_cleanly(self, client):
        """+v: exactly-at-limit values (255 / 20) ingest — and the at-limit
        policy_mode is an UNKNOWN value, proving the check is length-only:
        the raw value passthrough contract (v3) is preserved."""
        payload = dict(VALID_PAYLOAD)
        payload["target_resource"] = "t" * 255
        payload["policy_mode"] = "SOMETHING_NEW_" + "x" * 6  # 20 chars, unknown
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.target_resource == "t" * 255
        assert incident.policy_mode == "SOMETHING_NEW_" + "x" * 6


class TestIngestPolicyFields:
    """sentinel-ops-v3 Task 2.1: the policy gate's decision rides the
    ingest payload — stored raw, optional on the wire (absent -> null)."""

    def test_policy_fields_stored_raw(self, client):
        """+v: policy_mode + policy_reason land on the incident as sent."""
        payload = dict(VALID_PAYLOAD)
        payload["policy_mode"] = "MANUAL_REVIEW"
        payload["policy_reason"] = "manual_review is not an auto-remediation action (D8 row 1)"
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.policy_mode == "MANUAL_REVIEW"
        assert incident.policy_reason == payload["policy_reason"]

    def test_policy_fields_absent_store_null(self, client):
        """+v: a payload WITHOUT the fields (a pre-v3 reporter) ingests
        cleanly — both columns land as null, the clean legacy case."""
        response = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.policy_mode is None
        assert incident.policy_reason is None

    def test_policy_fields_explicit_null_store_null(self, client):
        """+v: an explicit null is the same as absent — null, never the
        string 'null'."""
        payload = dict(VALID_PAYLOAD)
        payload["policy_mode"] = None
        payload["policy_reason"] = None
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.policy_mode is None
        assert incident.policy_reason is None

    def test_unknown_policy_mode_stored_not_rejected(self, client):
        """+v: the enum domain is documented, not enforced at ingest — an
        unexpected mode is data (the dashboard renders it raw), never an
        ingest failure. The gate is the only writer and it only emits the
        three documented modes."""
        payload = dict(VALID_PAYLOAD)
        payload["policy_mode"] = "SOMETHING_NEW"
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.policy_mode == "SOMETHING_NEW"


class TestIngestConcurrency:
    """sentinel-ops-v6 Task 3.3 (D3): the dedup guard is atomic — the
    check-and-create runs serialized inside transaction.atomic() under the
    module lock, so concurrent identical ingests yield exactly one incident
    row and one ledger hit (the rca-pipeline "exactly one incident"
    scenario under concurrency)."""

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_identical_ingests_yield_one_incident(self):
        # transaction=True: worker threads commit on their own connections,
        # outside the per-test rollback — the suite flushes the tables after
        # the test instead, so nothing leaks into later tests.
        workers = 8
        barrier = threading.Barrier(workers)
        results = []
        results_lock = threading.Lock()

        def worker():
            from django.db import connection as db_connection

            client = Client()
            try:
                barrier.wait()  # every thread posts at the same instant
                response = json_post(client, "/api/v1/incidents", VALID_PAYLOAD)
                with results_lock:
                    results.append(response)
            finally:
                db_connection.close()

        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads), "a worker thread hung"

        assert len(results) == workers
        assert all(r.status_code == 201 for r in results)
        bodies = [r.json() for r in results]
        creators = [b for b in bodies if b["duplicate"] is False]
        absorptions = [b for b in bodies if b["duplicate"] is True]
        assert len(creators) == 1, "exactly one ingest may create the incident"
        assert len(absorptions) == workers - 1
        assert len({b["id"] for b in bodies}) == 1, "all responses name one incident"

        # Exactly one incident row for the evidence; every other post left
        # exactly one ledger hit (8 posts - 1 creator = 7 absorptions).
        assert (
            Incident.objects.filter(
                root_cause=VALID_PAYLOAD["root_cause"],
                target_resource=VALID_PAYLOAD["target_resource"],
            ).count()
            == 1
        )
        assert DuplicateHit.objects.count() == workers - 1


class TestIngestShapeValidation:
    """sentinel-ops-v9 (m20): the shape gate rejects declared-type
    violations BEFORE any database write, on every engine. The JSON types
    Python hands us are trapdoors — bool subclasses int (a JSON ``true``
    confidence would sail through the numeric check and store a fabricated
    1.0), and an explicit null is a stored None against the NOT NULL
    citations column (an unhandled IntegrityError 500). Every gap closes
    with a 4xx naming the field; null citations normalize to absent."""

    def test_bool_confidence_is_rejected_not_stored_as_1(self, client):
        payload = dict(VALID_PAYLOAD, confidence=True)
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "confidence" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_whitespace_root_cause_is_rejected(self, client):
        payload = dict(VALID_PAYLOAD, root_cause="   \t\n ")
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "root_cause" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_null_citations_normalize_to_absent(self, client):
        payload = dict(VALID_PAYLOAD, citations=None)
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.citations == []

    def test_non_array_citations_are_rejected(self, client):
        for bad in ("not-an-array", {"trace": 1}, 42):
            payload = dict(VALID_PAYLOAD, citations=bad)
            response = json_post(client, "/api/v1/incidents", payload)
            assert response.status_code == 400, bad
            assert "citations" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_non_object_non_null_roi_is_rejected(self, client):
        for bad in (42, "roi", [1, 2]):
            payload = dict(VALID_PAYLOAD, roi=bad)
            response = json_post(client, "/api/v1/incidents", payload)
            assert response.status_code == 400, bad
            assert "roi" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_null_roi_is_accepted_as_null(self, client):
        payload = dict(VALID_PAYLOAD, roi=None)
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        assert Incident.objects.get(pk=response.json()["id"]).roi is None


class TestIngestNonFiniteGuard:
    """sentinel-ops-v10 (M1): roi/citations numbers must be finite.

    json.loads accepts ``NaN``/``Infinity`` literals and ``1e400``
    overflows to ``inf`` — all three sail past the shape gate and raise
    at the jsonb write on Postgres. The per-field ``allow_nan=False``
    re-serialization rejects all three with a 400 naming the field.
    """

    def test_nan_and_infinity_literals_in_roi_are_rejected(self, client):
        # json.dumps (allow_nan default True) serializes these as the
        # NaN / Infinity / -Infinity literals the view's parser accepts.
        for bad in (float("nan"), float("inf"), float("-inf")):
            payload = dict(VALID_PAYLOAD, roi={"manual_estimate_minutes": bad})
            response = json_post(client, "/api/v1/incidents", payload)
            assert response.status_code == 400, bad
            assert "roi" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_infinity_literal_in_citations_is_rejected(self, client):
        payload = dict(
            VALID_PAYLOAD,
            citations=[{"trace_id": "trace-abc", "span_id": "span-1", "score": float("inf")}],
        )
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 400
        assert "citations" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_overflowed_1e400_literal_in_roi_is_rejected(self, client):
        # 1e400 exists only as raw JSON text: Python's json module parses
        # it to inf and no literal-based check sees it. Spliced in before
        # the body's closing brace.
        raw = json.dumps(VALID_PAYLOAD)
        raw = raw[: raw.rfind("}")] + ', "roi": {"manual_estimate_minutes": 1e400}}'
        response = client.post("/api/v1/incidents", data=raw, content_type="application/json")
        assert response.status_code == 400
        assert "roi" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_overflowed_1e400_literal_in_citations_is_rejected(self, client):
        raw = json.dumps(VALID_PAYLOAD)
        raw = raw[: raw.rfind("}")] + ', "citations": [{"trace_id": "t", "score": 1e400}]}'
        response = client.post("/api/v1/incidents", data=raw, content_type="application/json")
        assert response.status_code == 400
        assert "citations" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_finite_roi_and_citations_unchanged(self, client):
        payload = dict(
            VALID_PAYLOAD,
            roi={"manual_estimate_minutes": 90.0, "time_saved_minutes": None},
            citations=[{"trace_id": "trace-abc", "span_id": "span-1", "score": 0.75}],
        )
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        incident = Incident.objects.get(pk=response.json()["id"])
        assert incident.roi == payload["roi"]


class TestIngestPolicyModeTypeGate:
    """sentinel-ops-v10 (M1): policy_mode must be a JSON string.

    A non-string value slipped past the isinstance-guarded length check
    and stored raw — raising at the varchar write on Postgres. Now a 400
    naming the field. The None/absent legacy null case and the string
    passthrough (v3) are unchanged.
    """

    def test_non_string_policy_mode_is_rejected(self, client):
        for bad in (42, 3.5, True, ["auto"], {"mode": "auto"}):
            payload = dict(VALID_PAYLOAD, policy_mode=bad)
            response = json_post(client, "/api/v1/incidents", payload)
            assert response.status_code == 400, bad
            assert "policy_mode" in response.json()["detail"]
        assert Incident.objects.count() == 0

    def test_string_modes_still_ingest_raw(self, client):
        # Known and unknown modes within the limit — passthrough preserved.
        for i, mode in enumerate(("auto_execute", "some_unknown_mode")):
            payload = dict(VALID_PAYLOAD, root_cause=f"pool exhausted #{i}", policy_mode=mode)
            response = json_post(client, "/api/v1/incidents", payload)
            assert response.status_code == 201, mode
            incident = Incident.objects.get(pk=response.json()["id"])
            assert incident.policy_mode == mode

    def test_null_policy_mode_still_stores_null(self, client):
        payload = dict(VALID_PAYLOAD, policy_mode=None)
        response = json_post(client, "/api/v1/incidents", payload)
        assert response.status_code == 201
        assert Incident.objects.get(pk=response.json()["id"]).policy_mode is None
