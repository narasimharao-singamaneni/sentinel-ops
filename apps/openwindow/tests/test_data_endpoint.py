"""Tests for the additive GET /dashboard/data/ endpoint (Task 5.2)."""

import pytest
from django.test import Client

from openwindow.incidents.models import Incident

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    return Client()


def make_roi(class_name: str, saved: float | None) -> dict:
    return {
        "runbook_class": class_name,
        "manual_estimate_minutes": 90.0,
        "tool_time_minutes": 0.01 if saved is not None else None,
        "time_saved_minutes": saved,
        "breakdown": [
            {"item": "runbook_base", "label": "reference base", "minutes": 90.0}
        ],
    }


class TestDashboardData:
    def test_returns_counts_totals_and_incident_rows(self, client):
        Incident.objects.create(
            root_cause="DB query timeout",
            confidence=0.9,
            target_resource="person-api:/test/db-delay",
            status=Incident.Status.NEW,
            citations=[{"trace_id": "a" * 32, "span_id": "b" * 16, "source": "runbook:db_latency.md", "snippet": "504"}],
            dry_run_payload={"action": "reset_pool"},
            raw_log="504 ...",
            roi=make_roi("db_latency", 100.5),
        )
        Incident.objects.create(
            root_cause="Pool exhaustion",
            confidence=0.85,
            target_resource="person-api:/api/v1/active/workers",
            status=Incident.Status.EXECUTED,
            roi=make_roi("pool_exhaustion", 44.25),
        )
        Incident.objects.create(
            root_cause="Unmeasured incident",
            confidence=0.5,
            target_resource="person-api:unknown",
            status=Incident.Status.NEW,
            roi=None,
        )

        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        body = resp.json()

        # v6 (M4): the approved chip is gone (nothing writes APPROVED), and
        # duplicates counts the DuplicateHit ledger — 0 here, none absorbed.
        assert body["counts"] == {
            "total": 3,
            "new": 2,
            "executed": 1,
            "duplicate": 0,
        }
        # Cumulative total sums only the non-null roi values.
        assert body["totals"]["time_saved_minutes"] == pytest.approx(144.75)

        rows = {row["id"]: row for row in body["incidents"]}
        assert len(rows) == 3
        for row in rows.values():
            for field in (
                "root_cause",
                "confidence",
                "status",
                "target_resource",
                "citations",
                "dry_run_payload",
                "roi",
                "policy_mode",
                "policy_reason",
                "created_at",
            ):
                assert field in row, f"missing {field} in {row}"
            # v8 (M9 trim, D1): the heavyweight raw_log left the poll wire —
            # its sole wire path after ingest is the evidence endpoint.
            assert "raw_log" not in row, f"poll row must not carry raw_log: {row}"
        assert any(row["roi"] is None for row in rows.values())

        # v8 (D1) split contract, other half: the trimmed field stays
        # reachable through the evidence endpoint (the endpoint's own
        # behavior — 404, POST rejection, null — lives in
        # TestIncidentRawLogEndpoint).
        db_timeout = next(
            row for row in rows.values() if row["root_cause"] == "DB query timeout"
        )
        evidence = client.get(f"/dashboard/incidents/{db_timeout['id']}/raw-log/")
        assert evidence.status_code == 200
        assert evidence.json() == {"raw_log": "504 ..."}

    def test_only_null_roi_incidents_return_zero_total_not_500(self, client):
        for _ in range(2):
            Incident.objects.create(
                root_cause="no roi",
                confidence=0.4,
                target_resource="person-api:unknown",
                status=Incident.Status.NEW,
                roi=None,
            )

        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["counts"]["total"] == 2
        assert body["totals"]["time_saved_minutes"] == 0
        assert len(body["incidents"]) == 2
        assert all(row["roi"] is None for row in body["incidents"])


class TestCumulativeSavingsExecutedOnly:
    """approval-expiry-settlement D5 + D4's legacy rule: the cumulative
    headline sums EXECUTED outcomes only. Non-executed outcomes contribute
    0 — the analysis was real (agent time stays on each card) but the
    remediation never ran, so no phantom minutes enter the chip. Rows
    without an ``outcome`` key are legacy executed rows and keep counting."""

    def _create(self, roi, status=Incident.Status.NEW):
        return Incident.objects.create(
            root_cause="Pool exhaustion",
            confidence=0.85,
            target_resource="person-api:/api/v1/active/workers",
            status=status,
            roi=roi,
        )

    def test_non_executed_outcomes_contribute_zero(self, client):
        self._create(dict(make_roi("pool_exhaustion", 44.25), outcome="expired"))
        self._create(dict(make_roi("pool_exhaustion", 100.5), outcome="rejected"))
        self._create(dict(make_roi("db_latency", 60.0), outcome="manual_review"))
        self._create(dict(make_roi("db_latency", 30.0), outcome="not_executed"))

        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        assert resp.json()["totals"]["time_saved_minutes"] == 0
        # ...and the dashboard chip agrees (same helper, first paint).
        page = client.get("/dashboard/").content.decode()
        assert ">0.0 min<" in page

    def test_executed_and_legacy_rows_still_count(self, client):
        # Legacy: no outcome key at all — the demo's pre-change rows.
        self._create(make_roi("pool_exhaustion", 44.25), status=Incident.Status.EXECUTED)
        # Explicit executed.
        self._create(dict(make_roi("db_latency", 100.5), outcome="executed"))
        # One excluded neighbor proves the filter runs per row.
        self._create(dict(make_roi("pool_exhaustion", 999.0), outcome="expired"))

        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        assert resp.json()["totals"]["time_saved_minutes"] == pytest.approx(144.75)

    def test_null_roi_still_contributes_zero(self, client):
        """The pre-existing contract survives the filter: null roi is 0,
        never a 500."""
        self._create(None)
        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        assert resp.json()["totals"]["time_saved_minutes"] == 0


class TestDashboardDataPolicyFields:
    """sentinel-ops-v3 Task 2.2: /dashboard/data/ passes the policy gate's
    decision through raw — null for legacy incidents (pre-v3), the gate's
    exact strings otherwise."""

    def test_policy_fields_pass_through_raw(self, client):
        Incident.objects.create(
            root_cause="Pool exhaustion",
            confidence=0.85,
            target_resource="person-api:/api/v1/active/workers",
            status=Incident.Status.NEW,
            policy_mode="MANUAL_REVIEW",
            policy_reason="manual_review is not an auto-remediation action (D8 row 1)",
        )
        Incident.objects.create(
            root_cause="Legacy incident",
            confidence=0.5,
            target_resource="person-api:unknown",
            status=Incident.Status.NEW,
            # pre-v3 ingest: both columns null
        )

        resp = client.get("/dashboard/data/")
        assert resp.status_code == 200
        rows = {row["root_cause"]: row for row in resp.json()["incidents"]}

        v3 = rows["Pool exhaustion"]
        assert v3["policy_mode"] == "MANUAL_REVIEW"
        assert v3["policy_reason"] == (
            "manual_review is not an auto-remediation action (D8 row 1)"
        )

        legacy = rows["Legacy incident"]
        assert legacy["policy_mode"] is None
        assert legacy["policy_reason"] is None


class TestIncidentRawLogEndpoint:
    """sentinel-ops-v8 (D1): GET /dashboard/incidents/<pk>/raw-log/ — the
    raw log's sole wire path after ingest (the poll payload dropped it).
    Read-only; a pruned or never-present log rides as {"raw_log": null} —
    the renderer's falsy handling (no <pre> block), never "undefined"."""

    def test_returns_the_incident_raw_log(self, client):
        incident = Incident.objects.create(
            root_cause="DB query timeout",
            confidence=0.9,
            target_resource="person-api",
            status=Incident.Status.NEW,
            raw_log="504 ... database query timeout after 1.0s",
        )
        resp = client.get(f"/dashboard/incidents/{incident.id}/raw-log/")
        assert resp.status_code == 200
        assert resp.json() == {"raw_log": "504 ... database query timeout after 1.0s"}

    def test_unknown_incident_is_404(self, client):
        resp = client.get("/dashboard/incidents/999999/raw-log/")
        assert resp.status_code == 404

    def test_post_is_rejected(self, client):
        incident = Incident.objects.create(
            root_cause="DB query timeout",
            confidence=0.9,
            target_resource="person-api",
            status=Incident.Status.NEW,
            raw_log="504 ...",
        )
        resp = client.post(f"/dashboard/incidents/{incident.id}/raw-log/")
        assert resp.status_code == 405

    def test_pruned_or_absent_log_is_null_not_an_error(self, client):
        # Retention's shape: the incident survives, its raw_log is NULL.
        pruned = Incident.objects.create(
            root_cause="Pruned evidence",
            confidence=0.7,
            target_resource="person-api",
            status=Incident.Status.EXECUTED,
            raw_log="504 ...",
        )
        Incident.objects.filter(pk=pruned.pk).update(raw_log=None)
        # Never-present: ingest without a raw_log (the column defaults null).
        never = Incident.objects.create(
            root_cause="Never had a log",
            confidence=0.5,
            target_resource="person-api",
            status=Incident.Status.NEW,
        )
        for incident in (pruned, never):
            resp = client.get(f"/dashboard/incidents/{incident.id}/raw-log/")
            assert resp.status_code == 200
            assert resp.json() == {"raw_log": None}
        # Both incidents remain fully queryable on the poll wire.
        data = client.get("/dashboard/data/").json()
        assert {row["id"] for row in data["incidents"]} == {pruned.id, never.id}
