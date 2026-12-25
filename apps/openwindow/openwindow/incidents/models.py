from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class Incident(models.Model):
    """Represents an incident detected by the AIOps Sentinel."""

    class Status(models.TextChoices):
        """The incident lifecycle — only statuses with real writers remain
        (sentinel-ops-v6, M4): NEW is written at ingest, EXECUTED by
        Sentinel's guarded status route. APPROVED and DUPLICATE_IGNORED left
        the vocabulary — decisions live on Sentinel's approval row, and
        suppressed duplicates are ledger rows (:class:`DuplicateHit`), never
        incident states."""

        NEW = "NEW", "New"
        EXECUTED = "EXECUTED", "Executed"

    class PolicyMode(models.TextChoices):
        """The policy gate's decision (sentinel-ops-v3). Documented domain;
        NOT validated at ingest — the view stores whatever the gate sent
        (or null), the same raw-passthrough contract as the ROI object."""

        AUTO = "AUTO", "Auto"
        APPROVAL_REQUIRED = "APPROVAL_REQUIRED", "Approval Required"
        MANUAL_REVIEW = "MANUAL_REVIEW", "Manual Review"

    id = models.BigAutoField(primary_key=True)
    root_cause = models.TextField(help_text="Root cause description from Sentinel RCA")
    confidence = models.FloatField(
        help_text="Confidence score (0.0-1.0) from the RCA engine",
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
    )
    citations = models.JSONField(
        default=list,
        blank=True,
        help_text="List of evidence citations (trace_id, span_id, snippet)",
    )
    dry_run_payload = models.JSONField(
        default=dict,
        blank=True,
        help_text="Dry-run remediation payload from Sentinel",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.NEW,
        blank=True,
    )
    target_resource = models.CharField(
        max_length=255,
        help_text="Target resource identifier (e.g., 'person-api-db-pool')",
    )
    raw_log = models.TextField(
        null=True,
        blank=True,
        help_text="Raw log/evidence text reported with the incident (nullable)",
    )
    roi = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Per-incident ROI object (v2 RoiReport shape): manual_base_minutes, "
            "agent_seconds, tool_seconds, approval_wait_seconds, "
            "adjustment_factors (signature/service/confidence), "
            "time_saved_minutes (nullable)"
        ),
    )
    policy_mode = models.CharField(
        max_length=20,
        choices=PolicyMode.choices,
        null=True,
        blank=True,
        help_text=(
            "The policy gate's decision at ingest time (sentinel-ops-v3): "
            "AUTO / APPROVAL_REQUIRED / MANUAL_REVIEW; null for incidents "
            "ingested before v3"
        ),
    )
    policy_reason = models.TextField(
        null=True,
        blank=True,
        help_text=(
            "The gate's reason text for the decision (sentinel-ops-v3); "
            "null when the ingest payload carried none"
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"], name="idx_inc_status_created"),
            # sentinel-ops-v6 D5 — dedup narrows by target + window through
            # this index, then compares root_cause by equality over the
            # (few) matching rows: root_cause stays an unbounded TextField
            # with NO btree entry over it (a composite index over unbounded
            # text risks Postgres's btree value-size limit on long RCA
            # text). The old (root_cause, target_resource) index is gone.
            models.Index(fields=["target_resource", "created_at"], name="idx_inc_target_created"),
        ]

    def __str__(self) -> str:
        return f"[{self.status}] {self.root_cause} @ {self.target_resource}"


class DuplicateHit(models.Model):
    """One absorbed duplicate at ingest (sentinel-ops-v6 D2) — the
    append-only duplicate-hit ledger. One row per absorption event, written
    before the duplicate response; the ledger never deduplicates itself.

    The ledger is the sole record of suppressed duplicates: no marker
    Incident rows are created for them (a marker row would hijack the dedup
    guard's own SELECT and break the exactly-one-incident guarantee), and
    the dashboard's duplicates count is THIS table's row count — absorption
    is visible and countable instead of a silent disappearance.

    CASCADE: the ledger describes absorbed duplicates OF that incident; if
    the incident ever disappears, the entry has no referent (no incident
    deletion exists in scope — design Non-Goals)."""

    incident = models.ForeignKey(
        Incident,
        on_delete=models.CASCADE,
        related_name="duplicate_hits",
        help_text="The original incident this duplicate was absorbed into",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"DuplicateHit #{self.id} -> incident {self.incident_id}"
