"""Opt-in raw-log retention (sentinel-ops-v8, M9 retention / design D2).

The heavyweight raw log is the incident's supporting text — the incident
itself (status, roi, citations, dry-run payload, policy fields) is the
operational record and never expires here. This command NULLs the raw log of
incidents older than a retention window, through a single
``.filter(...).update(raw_log=None)`` — engine-agnostic, SQLite and
PostgreSQL alike.

Retention is OFF by default and always explicit operator intent: pruning
destroys evidence, an irreversible act. With no ``--days`` flag and no
``OPENWINDOW_RAW_LOG_RETENTION_DAYS`` knob, the command is inert — it
reports "retention not configured" and exits 0. Automation is a documented
cron/launchd wrapper around the command (README), never a built-in sweep.

Why NULL and not row deletion: deleting incidents would break the
dashboard's history and any external reference to the id.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from openwindow.incidents.models import Incident


class Command(BaseCommand):
    help = (
        "Set raw_log = NULL on incidents older than N days (opt-in retention; "
        "incidents, citations, dry-run payloads, and policy fields untouched). "
        "Default N comes from OPENWINDOW_RAW_LOG_RETENTION_DAYS; unset with no "
        "--days the command is inert."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help=(
                "retention window in days (default: the "
                "OPENWINDOW_RAW_LOG_RETENTION_DAYS setting)"
            ),
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days is None:
            days = settings.RAW_LOG_RETENTION_DAYS
        if days is None:
            self.stdout.write(
                "retention not configured — pass --days N or set "
                "OPENWINDOW_RAW_LOG_RETENTION_DAYS (nothing pruned)"
            )
            return
        cutoff = timezone.now() - timedelta(days=days)
        pruned = Incident.objects.filter(
            created_at__lt=cutoff,
            raw_log__isnull=False,
        ).update(raw_log=None)
        self.stdout.write(
            f"pruned raw_log from {pruned} incident(s) older than {days} day(s)"
        )