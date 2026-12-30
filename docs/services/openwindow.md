# openwindow Service Guide

openwindow is the Django app at `127.0.0.1:8003` in the Sentinel-Ops stack. It has four jobs:

1. **Incident store** — receives RCA results from Sentinel via `POST /api/v1/incidents`, validates them, and persists `Incident` rows (SQLite by default, PostgreSQL optional).
2. **Control Desk dashboard** — a single server-rendered HTML page (`/dashboard/`) that polls same-origin JSON endpoints to keep incident rows, KPIs, and time-saved totals live.
3. **Decision surface** — hosts the approval queue UI. The v1 approve view is retired; the thread-keyed, Sentinel-fed approval queue is the only place a remediation is approved, rejected, or acknowledged.
4. **Server-side proxies** — every dashboard action against Sentinel is proxied through openwindow with `httpx`, so the browser never fetches `:8001` directly and stays same-origin.

Source of truth for the whole stack: [architecture.md](../dev/architecture.md) (§4.3, §5.3, §7.3). Related docs: [HITL & execution](../concepts/hitl-and-execution.md), [policy gate](../concepts/policy-gate.md), [incident lifecycle](../guide/incident-lifecycle.md), [configuration reference](../reference/configuration.md), [Sentinel guide](aiops-sentinel.md), [person-api guide](person-api.md). The app's own README is [apps/openwindow/README.md](../../apps/openwindow/README.md).

## Proxy topology

```mermaid
graph LR
    B[Browser / operator] -->|same-origin HTTP :8003| OW[openwindow<br/>Django Control Desk]
    OW -->|httpx server-side proxies| S[aiops-sentinel<br/>127.0.0.1:8001]
    S -->|instrumented HTTP| P[person-api<br/>127.0.0.1:8002]
    S -->|POST /api/v1/incidents| OW
    S -->|POST /api/v1/incidents/id/status| OW
    OW --> DB[(Incident + DuplicateHit<br/>SQLite default / Postgres)]
```

The browser only ever talks to openwindow. Sentinel calls back into openwindow on two machine routes (ingest, guarded status write); both keep `@csrf_exempt` because a machine caller cannot satisfy a cookie-based CSRF layer (see [django_settings.py](../../apps/openwindow/openwindow/config/django_settings.py), "v4 D3 — the CSRF boundary").

## Data model

File: `apps/openwindow/openwindow/incidents/models.py`.

### Incident (verbatim)

```python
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
```

### Incident fields

| Field | Type | Null | Notes |
|---|---|---|---|
| `id` | BigAutoField PK | — | |
| `root_cause` | TextField | no | Unbounded; equality-compared for dedup. Whitespace-only rejected at ingest. |
| `confidence` | FloatField | no | 0.0–1.0 validators; ingest also range-checks. bool is rejected (Python bool subclasses int). |
| `citations` | JSONField (default `list`) | no | JSON null at ingest normalizes to `[]`. |
| `dry_run_payload` | JSONField (default `dict`) | no | Ingest stores `{}` when absent. |
| `status` | CharField(32) | blank=True | Only `NEW` (written at ingest) and `EXECUTED` (written by Sentinel's execute node) remain in v6. `APPROVED`/`DUPLICATE_IGNORED` are gone. |
| `target_resource` | CharField(255) | no | Length enforced at ingest from field metadata. |
| `raw_log` | TextField | yes | Heavyweight; off the poll wire since v8, served on demand. Prunable (see retention). |
| `roi` | JSONField | yes | Raw passthrough — the view never validates its shape, only its object-ness and finiteness. |
| `policy_mode` | CharField(20) | yes | Documented domain (`AUTO`/`APPROVAL_REQUIRED`/`MANUAL_REVIEW`) but raw passthrough: length-only validation, unknown strings stored as data. null = pre-v3 incident. |
| `policy_reason` | TextField | yes | null when the payload carried none. |
| `created_at` | DateTimeField | — | `auto_now_add`; drives dedup window, ordering, and pruning. |

### DuplicateHit (verbatim)

```python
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
```

| Field | Type | Notes |
|---|---|---|
| `id` | BigAutoField PK | |
| `incident` | FK → Incident, CASCADE | The original the duplicate was absorbed into. |
| `created_at` | DateTimeField | `auto_now_add`; ledger ordering. |

### Migration history (0001 → 0005)

All in `apps/openwindow/openwindow/incidents/migrations/`.

| Migration | Change |
|---|---|
| `0001_initial` | Creates `Incident` with `NEW`/`APPROVED`/`EXECUTED`/`DUPLICATE_IGNORED` statuses and indexes `idx_inc_status_created` + `idx_inc_dedup` on `(root_cause, target_resource)`. |
| `0002_alter_incident_citations_alter_incident_confidence_and_more` | Adds `blank=True` to `citations`, `dry_run_payload`, `status`; adds 0.0–1.0 validators to `confidence`. |
| `0003_incident_raw_log_incident_roi` | Adds `raw_log` (nullable TextField) and `roi` (nullable JSONField) — the end-to-end RCA pipeline change. |
| `0004_incident_policy_mode_incident_policy_reason` | Adds `policy_mode` (nullable CharField, choices AUTO/APPROVAL_REQUIRED/MANUAL_REVIEW) and `policy_reason` (nullable TextField) — the policy gate (v3). |
| `0005_v6_dead_statuses_duplicatehit_dedup_index` | Creates `DuplicateHit`; removes `idx_inc_dedup`; narrows `status` choices to `NEW`/`EXECUTED`; adds `idx_inc_target_created` on `(target_resource, created_at)`; adds the `DuplicateHit.incident` FK. |

### Dedup index (verbatim, from models.py Meta)

```python
            # sentinel-ops-v6 D5 — dedup narrows by target + window through
            # this index, then compares root_cause by equality over the
            # (few) matching rows: root_cause stays an unbounded TextField
            # with NO btree entry over it (a composite index over unbounded
            # text risks Postgres's btree value-size limit on long RCA
            # text). The old (root_cause, target_resource) index is gone.
            models.Index(fields=["target_resource", "created_at"], name="idx_inc_target_created"),
```

### Duplicate absorption at ingest

The guard and the create run serialized under a module-level lock (verbatim, `views.py`):

```python
# sentinel-ops-v6 D3 — single-process serialization for the ingest dedup
# guard: the check-and-create runs inside transaction.atomic() under this
# module-level lock, so two concurrent identical ingests yield exactly one
# incident and one ledger hit. The lock spans LOCAL DB WORK ONLY — no HTTP
# or external call may ride inside it (the ingest path makes none today;
# any collaborator that adds one must move it outside the lock or redesign
# the serialization). Every deployment is single-process (the launcher and
# the harness both run runserver --noreload); the multi-worker trigger and
# the DB-level swap are documented in design D3.
_INGEST_LOCK = threading.Lock()
```

The check-and-absorb handler (verbatim, `views.py`):

```python
    cutoff = timezone.now() - timedelta(minutes=10)
    with _INGEST_LOCK:
        with transaction.atomic():
            duplicate = (
                Incident.objects.filter(
                    root_cause=root_cause,
                    target_resource=target_resource,
                    created_at__gte=cutoff,
                )
                .order_by("-created_at")
                .first()
            )

            if duplicate:
                # v6 D2 — the absorption is RECORDED, never materialized:
                # one append-only ledger row referencing the original. No
                # marker incident row: the guard's own SELECT above would
                # match a marker and chain subsequent duplicates into it.
                DuplicateHit.objects.create(incident=duplicate)
                return JsonResponse(
                    {
                        "id": duplicate.id,
                        "root_cause": duplicate.root_cause,
                        "target_resource": duplicate.target_resource,
                        "confidence": duplicate.confidence,
                        "created_at": duplicate.created_at.isoformat(),
                        "duplicate": True,
                        "message": f"Duplicate incident already tracked (id={duplicate.id}, created {duplicate.created_at.isoformat()})",
                    },
                    status=201,
                )
```

Absorption is recorded, never materialized: no marker `Incident` row is created (a marker would be matched by the guard's own SELECT and chain later duplicates into it), and the dashboard's duplicates chip counts `DuplicateHit` rows. The response is always 201 — a duplicate returns the original's identifiers with `"duplicate": true`.

```mermaid
flowchart TD
    A[POST /api/v1/incidents] --> B{JSON body parses<br/>to an object?}
    B -->|no| B1[400 Invalid JSON]
    B -->|yes| C{Shape gate:<br/>root_cause str non-blank,<br/>confidence number 0.0-1.0,<br/>target_resource str,<br/>citations list or null,<br/>roi dict or null,<br/>finite JSON, lengths ok}
    C -->|fail| C1[400 naming the field]
    C -->|pass| D[Acquire _INGEST_LOCK<br/>+ transaction.atomic]
    D --> E{Incident with same<br/>root_cause + target_resource<br/>within 10 minutes?}
    E -->|yes| F[DuplicateHit.objects.create<br/>append-only ledger row]
    F --> G[201: original id,<br/>duplicate: true]
    E -->|no| H[Incident.objects.create<br/>status=NEW, policy fields raw]
    H --> I[201: created incident,<br/>duplicate: false]
```

## URLs and endpoints

All routes come from `apps/openwindow/openwindow/incidents/urls.py`:

```python
urlpatterns = [
    # Readiness
    path("health/", health, name="health"),

    # Dashboard
    path("dashboard/", dashboard, name="dashboard"),
    path("dashboard/data/", dashboard_data, name="dashboard_data"),
    # v8 (M9 trim): the raw log's on-demand evidence path — the poll payload
    # dropped it; the dashboard fetches this when an operator opens a row's
    # evidence details (cached per incident id for the session).
    path(
        "dashboard/incidents/<int:pk>/raw-log/",
        dashboard_incident_raw_log,
        name="dashboard_incident_raw_log",
    ),

    # Dashboard -> Sentinel proxy views (Task 5.5): the browser stays
    # same-origin; every Sentinel call happens server-side via httpx.
    path("dashboard/approvals/", dashboard_approvals, name="dashboard_approvals"),
    path(
        "dashboard/approvals/<str:thread_id>/decision/",
        dashboard_execute_decision,
        name="dashboard_execute_decision",
    ),
    path(
        "dashboard/approvals/<str:thread_id>/acknowledge/",
        dashboard_acknowledge,
        name="dashboard_acknowledge",
    ),
    path("dashboard/decisions/", dashboard_decisions, name="dashboard_decisions"),
    path("dashboard/operations/", dashboard_operations, name="dashboard_operations"),
    path(
        "dashboard/operations/history/",
        dashboard_operations_history,
        name="dashboard_operations_history",
    ),
    path(
        "dashboard/operations/reconcile/",
        dashboard_reconcile,
        name="dashboard_reconcile",
    ),
    path("dashboard/operations/retry/", dashboard_retry, name="dashboard_retry"),

    path("", dashboard, name="dashboard_root"),

    # API: Ingest incident
    path("api/v1/incidents", ingest_incident, name="ingest_incident"),

    # API: Update measured ROI for an ingested incident
    path("api/v1/incidents/<int:incident_id>/roi", update_incident_roi, name="update_incident_roi"),

    # API: Guarded incident-status write (Task 5.5) — Sentinel's execute
    # node is the sole writer; replaces the retired v1 approve view.
    path(
        "api/v1/incidents/<int:incident_id>/status",
        update_incident_status,
        name="update_incident_status",
    ),
]
```

| Path | Method | Kind | Notes |
|---|---|---|---|
| `/health/` | GET | JSON | Readiness probe (`{"status": "healthy", "service": "openwindow"}`). |
| `/` and `/dashboard/` | GET | HTML | The Control Desk page. |
| `/dashboard/data/` | GET | JSON | Poll feed `{counts, totals, incidents}` — light rows, no `raw_log` (v8). |
| `/dashboard/incidents/<id>/raw-log/` | GET | JSON | On-demand raw log; `{"raw_log": null}` when absent or pruned. |
| `/dashboard/approvals/` | GET | JSON proxy | Sentinel `GET /api/v1/approvals?status=PENDING`, unwrapped to `{items: [...]}`. Read-only GETs carry no control token. |
| `/dashboard/approvals/<thread_id>/decision/` | POST | JSON proxy | Approve/reject → Sentinel `POST /api/v1/execute`. CSRF-protected; control token on the outbound call. |
| `/dashboard/approvals/<thread_id>/acknowledge/` | POST | JSON proxy | → Sentinel `POST /api/v1/approvals/{thread_id}/acknowledge`. CSRF-protected; tokened. |
| `/dashboard/decisions/` | GET | JSON proxy | Settled rows only: `status=REJECTED,EXPIRED,ACKNOWLEDGED`. APPROVED/AUTO_APPROVED are deliberately absent — their outcome is the operation's, read in execution history. |
| `/dashboard/operations/` | GET | JSON proxy | Reconciliation queue: operations with `status=UNKNOWN`. |
| `/dashboard/operations/history/` | GET | JSON proxy | Execution history: every operation, no status filter. |
| `/dashboard/operations/reconcile/` | POST | JSON proxy | Body `{operation_id}` → Sentinel `POST /api/v1/operations/{id}/reconcile`. CSRF-protected; tokened. |
| `/dashboard/operations/retry/` | POST | JSON proxy | Body `{operation_id}` → Sentinel `POST /api/v1/operations/{id}/retry`. CSRF-protected; tokened. |
| `/api/v1/incidents` | POST | JSON API | Ingest (Sentinel → openwindow). `@csrf_exempt`, unthrottled on loopback. |
| `/api/v1/incidents/<id>/roi` | POST | JSON API | ROI write-back. `@csrf_exempt`. |
| `/api/v1/incidents/<id>/status` | POST | JSON API | Guarded status write; only `{"status": "EXECUTED"}` is legal. `@csrf_exempt`. Sole writer: Sentinel's execute node. |

**Control token.** openwindow itself has no auth layer. `SENTINEL_CONTROL_TOKEN` is an *outbound* credential: the proxies present it as `Authorization: Bearer` on their mutator calls (execute/acknowledge/reconcile/retry are tokened on Sentinel's side). Unconfigured, no header rides and Sentinel fail-closes its mutators — the chain stays closed. Outbound identifiers are validated against their generators' shapes before any URL is built, so a malformed `thread_id`/`operation_id` gets a 400 with zero egress:

```python
OPERATION_ID_RE = re.compile(r"^op-[0-9a-f]{32}$")
THREAD_ID_RE = re.compile(r"^incident-[0-9a-f]{16}-[0-9a-f]{8}$")
```

## Approval queue and decision flow

The incident list is read-only. Decisions are keyed by Sentinel's `thread_id`, not by incident id — the v1 approve view (incident-keyed, optimistic status mark) is dead. The incident's `status` field is written by exactly one place: Sentinel's graph `execute_remediation` node, through the guarded status route.

```mermaid
flowchart TD
    S[Sentinel creates approval row<br/>PENDING, thread_id] --> Q[Operator opens /dashboard/]
    Q --> P[Page JS polls /dashboard/approvals/<br/>proxy to sentinel /api/v1/approvals?status=PENDING]
    P --> D{Operator decides}
    D -->|Approve / Reject| E[POST /dashboard/approvals/thread_id/decision/<br/>CSRF + THREAD_ID_RE validated]
    E --> X[Proxy: POST sentinel /api/v1/execute<br/>body thread_id/approved/approved_by/note<br/>+ Bearer control token]
    D -->|Acknowledge| K[POST /dashboard/approvals/thread_id/acknowledge/]
    K --> X2[Proxy: POST sentinel<br/>/api/v1/approvals/thread_id/acknowledge]
    X --> R{Execute outcome}
    R -->|approved, executes| G[Sentinel graph execute_remediation]
    G --> ST[POST /api/v1/incidents/id/status<br/>body status=EXECUTED — sole status writer]
    R -->|rejected / expired /<br/>already_decided| H[Approval settled on Sentinel;<br/>incident untouched]
    R -->|operation UNKNOWN or FAILED| RC[Reconciliation queue<br/>/dashboard/operations/]
    RC --> RR[Operator: reconcile or retry<br/>POST /dashboard/operations/reconcile/ or retry/]
```

### Taking a decision (verbatim, `views.py`)

```python
@require_http_methods(["POST"])
def dashboard_execute_decision(request, thread_id):
    """POST /dashboard/approvals/<thread_id>/decision/ — approve or reject a
    pending approval through Sentinel's v2 execute contract. The proxy
    builds {thread_id, approved, approved_by, note} SERVER-SIDE (the v1 view
    could not: it was keyed by incident id) and maps the lifecycle outcome
    to a plain-text message. No mapping outcome writes incident status.

    v4: CSRF-protected (@csrf_exempt removed — the dashboard JS rides the
    X-CSRFToken header) and the thread_id is validated against the
    generator's shape BEFORE the outbound URL is built."""
    if not THREAD_ID_RE.match(thread_id):
        return JsonResponse(
            {"detail": "thread_id is malformed — expected incident-{16 hex}-{8 hex}"},
            status=400,
        )
    payload = _json_body(request)
    if payload is None or not isinstance(payload.get("approved"), bool):
        return JsonResponse(
            {"detail": 'Body must be a JSON object with "approved" (bool)'},
            status=400,
        )
    approved_by = payload.get("approved_by") or DEFAULT_OPERATOR
    if not isinstance(approved_by, str) or not (0 < len(approved_by) <= 100):
        return JsonResponse(
            {"detail": "approved_by must be a string of 1-100 characters"}, status=400
        )

    try:
        with _sentinel_client() as client:
            resp = client.post(
                "/api/v1/execute",
                json={
                    "thread_id": thread_id,
                    "approved": payload["approved"],
                    "approved_by": approved_by,
                    "note": payload.get("note") or None,
                },
                headers=_control_headers(),
            )
```

Outcome mapping lives in `_map_execute_outcome`: Sentinel's six-outcome execute lifecycle (EXECUTED, REJECTED, EXPIRED, ALREADY_DECIDED, NOT_FOUND, IN_PROGRESS) becomes `{ok, status, message}` plain text. No mapping outcome writes incident status — EXECUTED on the incident means Sentinel acknowledged the execution; the incident shows it after refresh, written by the guarded status route.

### Relaying to Sentinel (verbatim, `views.py`)

```python
def _control_headers() -> dict[str, str]:
    """v4 D1 — the shared control-plane credential the proxies present on
    their MUTATOR calls to Sentinel (execute/acknowledge/reconcile/retry
    are tokened there). Read-only GET feeds never carry it — Sentinel's
    GETs never consult the token. Unconfigured: no header rides and
    Sentinel fail-closes its mutators (the chain stays closed)."""
    token = getattr(settings, "SENTINEL_CONTROL_TOKEN", None)
    return {"Authorization": f"Bearer {token}"} if token else {}


def _sentinel_client() -> httpx.Client:
    """Client bound to SENTINEL_URL with the 5s timeout. The transport seam
    (D12 — everything a test doubles is a constructor argument, never a
    patch) lets tests inject httpx.MockTransport via
    @override_settings(SENTINEL_HTTP_TRANSPORT=...); production leaves it
    None (httpx's real transport)."""
    return httpx.Client(
        base_url=settings.SENTINEL_URL,
        timeout=settings.SENTINEL_TIMEOUT,
        transport=getattr(settings, "SENTINEL_HTTP_TRANSPORT", None),
    )
```

Failure posture is uniform: transport failure, non-200, and malformed 200 bodies all ride back as 200 JSON with `{ok: false, status, message}` — the dashboard JS reads the envelope, never an HTTP error. An unreachable Sentinel on a decision is explicitly "decision NOT recorded (no claim happened, so a retry is safe)."

### Reconciliation and execution history

- **Reconciliation queue** (`/dashboard/operations/`) — Sentinel operations awaiting reconciliation (`status=UNKNOWN`). There is no timer and no automatic reconcile/retry; the operator's buttons and the CLI are the only triggers.
- **Execution history** (`/dashboard/operations/history/`) — every operation, no status filter (AUTO and approved alike).
- **Decision history** (`/dashboard/decisions/`) — settled rows only (`REJECTED`, `EXPIRED`, `ACKNOWLEDGED`).

The reconcile/retry proxies share `_post_operation`, which whitelists the action segment (`OPERATION_ACTIONS = ("reconcile", "retry")`), maps 404 → not-found, 409 → Sentinel's guard refusal as plain text (the stale-click path), and validates a 200's `operation` object before pass-through.

### Guarded status write (verbatim core, `views.py`)

```python
            if not isinstance(payload, dict) or payload.get("status") != "EXECUTED":
                return JsonResponse(
                    {"detail": 'Only {"status": "EXECUTED"} is a legal write'},
                    status=400,
                )

            if incident.status == Incident.Status.EXECUTED:
                # Idempotent — the node may re-call after an ALREADY_SUCCEEDED short
                # circuit; the row is already where the write wants it.
                return JsonResponse({"id": incident.id, "status": incident.status}, status=200)

            # NEW -> EXECUTED (the node's only legal transition).
            incident.status = Incident.Status.EXECUTED
            incident.save(update_fields=["status"])
```

The read-check-write is serialized twice: `_STATUS_LOCK` (the SQLite layer — Django's deferred BEGIN makes read→write lock upgrades collide instantly on SQLite) and `select_for_update` (the Postgres layer). Response order: 404 → 400 → idempotent 200 → transition 200.

## Raw-log retention

The heavyweight `raw_log` is supporting text; the incident itself never expires. `prune_raw_logs` (`apps/openwindow/openwindow/incidents/management/commands/prune_raw_logs.py`) NULLs the raw log of old incidents and leaves every other field untouched. Retention is opt-in and always explicit — no built-in sweep.

```python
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
```

Invocation (per the app README — automation is a cron/launchd wrapper around this, never a scheduled sweep):

```sh
cd apps/openwindow
uv run python manage.py prune_raw_logs --days 30
```

A pruned incident's evidence opens with an honest empty state: `/dashboard/incidents/<id>/raw-log/` answers `{"raw_log": null}` (the DB cannot distinguish pruned from never-present — both NULL).

## Django settings

File: `apps/openwindow/openwindow/config/django_settings.py`.

**SECRET_KEY — localhost-only caveat.** The key is a hardcoded dev placeholder. That is acceptable only because the stack binds loopback; it must never be treated as a production secret.

```python
# Keep secret key simple for dev/test
SECRET_KEY = "django-insecure-openwindow-dev-key-change-me"  # noqa: S105

DEBUG = os.getenv("DJANGO_DEBUG", "false").strip().lower() in ("1", "true", "yes")
ALLOWED_HOSTS = [h.strip() for h in os.getenv("DJANGO_ALLOWED_HOSTS", "").split(",") if h.strip()]

# Use the incidents app alongside existing modules
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "openwindow.incidents",
]
```

With no `DJANGO_ALLOWED_HOSTS`, the allow-list is empty — set it explicitly for any real bind (the launcher's runbook uses `127.0.0.1,localhost`).

**Database — SQLite by default** (`DJANGO_DB_URL` switches to PostgreSQL):

```python
DJANGO_DB_URL = os.getenv("DJANGO_DB_URL")
if DJANGO_DB_URL:
    DATABASES = {"default": _postgres_from_url(DJANGO_DB_URL)}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.getenv("DJANGO_DB", os.path.join(BASE_DIR, "db.sqlite3")),
        }
    }
```

Note the single middleware entry — only `CsrfViewMiddleware`. The four browser-originated proxy views are CSRF-protected; the three server-to-server routes (ingest, ROI write-back, guarded status) keep `@csrf_exempt`.

**Sentinel connection:**

```python
SENTINEL_URL = os.getenv("SENTINEL_URL", "http://127.0.0.1:8001")

SENTINEL_CONTROL_TOKEN = os.getenv("SENTINEL_CONTROL_TOKEN")

SENTINEL_HTTP_TRANSPORT = None

SENTINEL_TIMEOUT = float(os.getenv("SENTINEL_TIMEOUT", "5.0"))

_retention_raw = os.getenv("OPENWINDOW_RAW_LOG_RETENTION_DAYS", "").strip()
RAW_LOG_RETENTION_DAYS = int(_retention_raw) if _retention_raw else None
```

| Setting | Env var | Default | Purpose |
|---|---|---|---|
| `SENTINEL_URL` | `SENTINEL_URL` | `http://127.0.0.1:8001` | Base URL every proxy posts to. |
| `SENTINEL_CONTROL_TOKEN` | `SENTINEL_CONTROL_TOKEN` | unset | Outbound Bearer credential on mutator calls; unconfigured = Sentinel mutators fail closed. |
| `SENTINEL_TIMEOUT` | `SENTINEL_TIMEOUT` | `5.0` | Seconds; malformed values fail loudly at settings import. |
| `SENTINEL_HTTP_TRANSPORT` | — (settings only) | `None` | Test seam (D12): tests inject `httpx.MockTransport` via `@override_settings`. |
| `RAW_LOG_RETENTION_DAYS` | `OPENWINDOW_RAW_LOG_RETENTION_DAYS` | `None` | Default `--days` for `prune_raw_logs`; malformed values fail at import. |
| `DJANGO_DEBUG` | `DJANGO_DEBUG` | `false` | |
| `DJANGO_ALLOWED_HOSTS` | `DJANGO_ALLOWED_HOSTS` | empty | Comma-separated. |
| `DJANGO_DB_URL` | `DJANGO_DB_URL` | unset | `postgres://` URL → PostgreSQL; unset = SQLite. |
| `DJANGO_DB` | `DJANGO_DB` | `db.sqlite3` | SQLite path (when `DJANGO_DB_URL` unset). |

Full configuration reference: [configuration.md](../reference/configuration.md).

## Dashboard pages

There is exactly one HTML page; everything else is JSON feeds and partial templates. No static files exist — CSS and JS are inline in `dashboard.html` (offline-assets rule; the connection pill names the Sentinel target scheme-less, e.g. `127.0.0.1:8001`, never a URL).

| Template | Role |
|---|---|
| `templates/incidents/dashboard.html` (1326 lines) | The Control Desk. Topbar with three pills (Sentinel connection, openwindow health via `/health/`, refresh cadence), KPI chips (total / new / executed / duplicates-from-ledger), the incident table, and four drawer sections: Approval queue (`/dashboard/approvals/`), Reconciliation queue (`/dashboard/operations/`), Decision history (`/dashboard/decisions/`), Execution history (`/dashboard/operations/history/`). One poll cadence drives all sections; on-change DOM updates only. Approve/reject, acknowledge, reconcile, and retry buttons post to the proxy endpoints with the `X-CSRFToken` header. |
| `templates/incidents/_incident_row.html` | One table row: id, status badge (+ MANUAL REVIEW badge/reason from `policy_mode`), root cause, confidence pill, target, evidence `<details>` (citations, dry-run payload JSON, inline raw log on first render), created-at, and the ROI card include. |
| `templates/incidents/_incident_roi.html` | The ROI card: manual base, agent/tool/approval-wait seconds, three adjustment factors, and the time-saved headline — suppressed in favor of an outcome line (`outcome_label`) for non-executed outcomes; "pending approval — no decision yet" for an `APPROVAL_REQUIRED` incident with no ROI yet. |

Template filters live in `templates`-adjacent `incidents/templatetags/incident_extras.py`: `to_json`, `mins2`, `secs1`, `is_negative`, `is_number` (the missing-key guard — Django renders missing dict keys as `''`, which passes `is not None`), `pct`, `conf_class`, `outcome_label`.

## Tests

File names and docstrings from `apps/openwindow/tests/` (not run here; zero-mock discipline — Sentinel doubles are `httpx.MockTransport` through the `SENTINEL_HTTP_TRANSPORT` seam, never `unittest.mock.patch`):

| File | Coverage (per docstring) |
|---|---|
| `conftest.py` | Pytest setup: path + `DJANGO_SETTINGS_MODULE`, explicit Django setup before pytest-django. |
| `test_models.py` | Model creation and valid data (positive-path Incident tests). |
| `test_ingest.py` | Ingest endpoint & the 10-minute idempotency guard (includes threading/concurrency legs). |
| `test_ingest_contract.py` | Extended ingest contract: `GET /health/`, additive `raw_log`/`roi` persistence, additive `duplicate` response flag, unchanged validation, ROI update endpoint. |
| `test_data_endpoint.py` | The additive `GET /dashboard/data/` endpoint (counts, totals, light incident rows). |
| `test_dashboard.py` | Dashboard, the guarded incident-status route, and the Sentinel proxy layer (Task 5.5 execute-contract flip); generator-shaped `thread_id`/`operation_id` fixtures. |
| `test_prune_raw_logs.py` | `prune_raw_logs`: pruning expires raw logs not incidents; inert until configured; knob default; already-null filter; idempotent re-runs. Engine-parity leg lives in the Postgres-backed integration harness (`integration/tests/test_e2e_raw_log_retention.py`). |

## Incident ingest → decision flow, end to end

```mermaid
sequenceDiagram
    participant S as aiops-sentinel (:8001)
    participant O as openwindow (:8003)
    participant B as Browser
    participant P as person-api (:8002)

    S->>O: POST /api/v1/incidents (RCA result)
    O->>O: validate, dedup guard, store Incident NEW or DuplicateHit
    O-->>S: 201 {id, duplicate}
    B->>O: GET /dashboard/ (HTML)
    B->>O: poll /dashboard/data/ + /dashboard/approvals/ (proxied)
    O->>S: GET /api/v1/approvals?status=PENDING
    B->>O: POST /dashboard/approvals/{thread_id}/decision/ {approved}
    O->>S: POST /api/v1/execute (Bearer token)
    S->>P: guarded remediation HTTP
    S-->>O: POST /api/v1/incidents/{id}/status {"status": "EXECUTED"}
    O-->>S: 200 {status: EXECUTED}
    B->>O: poll /dashboard/data/ — incident shows EXECUTED
```

Details of Sentinel-side behavior: [aiops-sentinel.md](aiops-sentinel.md). HITL semantics and decision auditing: [hitl-and-execution.md](../concepts/hitl-and-execution.md). Lifecycle states: [incident-lifecycle.md](../guide/incident-lifecycle.md).