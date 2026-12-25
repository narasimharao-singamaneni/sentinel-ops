"""Tests for the prune_raw_logs management command (sentinel-ops-v8, D2).

Covers the spec's two scenarios — pruning expires raw logs, not incidents;
retention is inert until configured — plus the knob default, the
already-null filter, and idempotent re-runs. The engine-parity leg
(``.only(...)`` / ``.filter(...).update()`` on PostgreSQL) lives in
integration/tests/test_e2e_raw_log_retention.py (v6 precedent: engine-
divergence checks run against the harness's Postgres-backed openwindow).
"""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from openwindow.incidents.models import Incident

pytestmark = pytest.mark.django_db


def _run(*args, **kwargs):
    """Run the command, capturing its stdout (the report IS the contract)."""
    out = StringIO()
    call_command("prune_raw_logs", *args, stdout=out, **kwargs)
    return out.getvalue()


def _make_incident(raw_log="504 ...", days_old=0, **fields):
    inc = Incident.objects.create(
        root_cause=fields.pop("root_cause", "DB query timeout"),
        confidence=fields.pop("confidence", 0.9),
        target_resource=fields.pop("target_resource", "person-api"),
        status=fields.pop("status", Incident.Status.NEW),
        raw_log=raw_log,
        **fields,
    )
    if days_old:
        # auto_now_add ignores explicit values on insert — backdate via update.
        Incident.objects.filter(pk=inc.pk).update(
            created_at=timezone.now() - timedelta(days=days_old)
        )
        inc.refresh_from_db()
    return inc


class TestPruneRawLogs:
    def test_eligible_old_rows_pruned_everything_else_survives(self):
        """Spec: pruning expires raw logs, not incidents — the raw log goes
        NULL while the incident and every other evidence field remain."""
        old = _make_incident(
            days_old=10,
            citations=[{"kind": "trace", "ref": "a" * 32}],
            dry_run_payload={"action": "reset_pool"},
            roi={"time_saved_minutes": 12.5},
            policy_mode="MANUAL_REVIEW",
            policy_reason="fail-safe",
        )
        out = _run("--days", "5")
        assert "pruned raw_log from 1 incident(s)" in out

        old.refresh_from_db()
        assert old.raw_log is None
        # The incident survives, fully queryable, every other field intact.
        assert Incident.objects.filter(pk=old.pk).exists()
        assert old.root_cause == "DB query timeout"
        assert old.citations == [{"kind": "trace", "ref": "a" * 32}]
        assert old.dry_run_payload == {"action": "reset_pool"}
        assert old.roi == {"time_saved_minutes": 12.5}
        assert old.policy_mode == "MANUAL_REVIEW"
        assert old.policy_reason == "fail-safe"
        assert old.status == Incident.Status.NEW

    def test_non_eligible_rows_untouched(self):
        fresh = _make_incident(days_old=0)
        recent = _make_incident(days_old=4, root_cause="Pool exhaustion")
        _run("--days", "5")
        fresh.refresh_from_db()
        recent.refresh_from_db()
        assert fresh.raw_log == "504 ..."
        assert recent.raw_log == "504 ..."

    def test_inert_when_unconfigured(self):
        """Spec: no window and no flag -> nothing pruned, the command
        reports retention is not configured, exit 0 (call_command returning
        without raising IS the exit-0 contract)."""
        _make_incident(days_old=365)
        with override_settings(RAW_LOG_RETENTION_DAYS=None):
            out = _run()
        assert "retention not configured" in out
        inc = Incident.objects.get()
        assert inc.raw_log == "504 ..."

    def test_knob_provides_the_default_window(self):
        """The OPENWINDOW_RAW_LOG_RETENTION_DAYS knob (settings surface)
        stands in for --days; the flag still wins when both are present."""
        old = _make_incident(days_old=10)
        fresh = _make_incident(days_old=1, root_cause="Pool exhaustion")
        with override_settings(RAW_LOG_RETENTION_DAYS=7):
            out = _run()
        assert "retention not configured" not in out
        assert "pruned raw_log from 1 incident(s)" in out
        old.refresh_from_db()
        fresh.refresh_from_db()
        assert old.raw_log is None
        assert fresh.raw_log == "504 ..."

        # Flag overrides the knob: with --days 0, `fresh` (1 day old, still
        # log-bearing) is eligible — the knob's 7-day window would have left
        # it alone (pruned count 0). The flag's window is the one applied.
        with override_settings(RAW_LOG_RETENTION_DAYS=7):
            out2 = _run("--days", "0")
        assert "pruned raw_log from 1 incident(s)" in out2
        fresh.refresh_from_db()
        assert fresh.raw_log is None

    def test_idempotent_rerun(self):
        _make_incident(days_old=10)
        first = _run("--days", "5")
        second = _run("--days", "5")
        assert "pruned raw_log from 1 incident(s)" in first
        assert "pruned raw_log from 0 incident(s)" in second
        assert Incident.objects.filter(raw_log__isnull=False).count() == 0

    def test_null_raw_logs_are_not_counted(self):
        """The isnull=False guard: rows that already carry no log are not
        "pruned" — the count reports actual work, never phantom hits."""
        _make_incident(raw_log=None, days_old=10)
        out = _run("--days", "5")
        assert "pruned raw_log from 0 incident(s)" in out

    def test_days_zero_prunes_everything_with_a_log(self):
        """--days 0: cutoff = now — every incident with a log is eligible
        (the walkthrough's shape)."""
        _make_incident(days_old=0)
        out = _run("--days", "0")
        assert "pruned raw_log from 1 incident(s)" in out
        assert Incident.objects.get().raw_log is None