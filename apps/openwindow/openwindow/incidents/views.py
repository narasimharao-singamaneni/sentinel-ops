"""Django views for OpenWindow Incident Ingestion & Dashboard."""

import json
import re
import threading
from datetime import timedelta

import httpx
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from openwindow.incidents.models import DuplicateHit, Incident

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

# sentinel-ops-v9 m21 — same serialization shape as _INGEST_LOCK, for the
# incident-status read-check-write (v9 triage: "lock only"). Why a process
# lock AND a row lock: Django's transaction.atomic emits a DEFERRED BEGIN
# with no supported way to make it BEGIN IMMEDIATE, and SQLite refuses to
# retry a read->write lock upgrade — two concurrent read-check-write
# transactions collide instantly with "database is locked" (measured: 8/8
# threads crash, WAL does not help; the busy handler only serializes
# write-first transactions, which Django never emits). The process lock
# removes that collision window within the process (every deployment is
# single-process — same fact _INGEST_LOCK's header records); the
# select_for_update row lock covers multi-process Postgres deployments.
# Spans LOCAL DB WORK ONLY — no HTTP or external call may ride inside it.
_STATUS_LOCK = threading.Lock()


@require_GET
def health(request):
    """Readiness probe used by the live test harness/certification."""
    return JsonResponse({"status": "healthy", "service": "openwindow"})


@csrf_exempt
@require_http_methods(["POST"])
def ingest_incident(request):
    """Ingest an RCA result into the Control Desk.

    - Validates required fields: root_cause, confidence, target_resource.
    - Validates field SHAPES before any write (sentinel-ops-v9, m20): a
      bool confidence (Python's bool subclasses int — ``true`` would
      otherwise store a fabricated 1.0), a whitespace-only root_cause
      (dedup-distinct junk), non-array citations, and a non-object
      non-null roi all -> 4xx naming the field, never a 500, on every
      engine. JSON-null citations normalize to absent ([]). Non-finite
      floats in roi/citations (sentinel-ops-v10 M1) — NaN/Infinity
      literals or an overflowed literal like ``1e400``, which json.loads
      accepts as inf — -> 400 naming the field, never a 500: the jsonb
      write raises on every engine otherwise.
    - Validates lengths against the schema (sentinel-ops-v6 D4): an
      over-length target_resource or policy_mode -> 400 naming the field,
      never a 500, on every engine. policy_mode must additionally be a
      string when present (v10 M1 — a non-string would raise at the
      varchar write); among strings it stays length-only, so the raw value
      passthrough contract (v3) is preserved.
    - Enforces the 10-minute idempotency guard on (root_cause,
      target_resource), atomically under the in-process lock (v6 D3).
    - Returns the created incident (NEW), or on absorption the existing
      incident's identifiers with duplicate: true — never a phantom
      lifecycle status — and appends one DuplicateHit ledger row (v6 D2).
    """
    # Parse JSON body
    try:
        payload = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"detail": "Invalid JSON body"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"detail": "Request body must be a JSON object"}, status=400)

    # --- Input validation ---
    # Shape gate (sentinel-ops-v9, m20): every declared-type violation is
    # rejected HERE, before any database write, on every engine. The JSON
    # types Python hands us are trapdoors: bool subclasses int (a JSON
    # ``true`` confidence would sail through the numeric check and store
    # 1.0), and an explicit null is a stored None against a NOT NULL
    # column (citations) — neither may reach the DB.
    root_cause = payload.get("root_cause")
    confidence = payload.get("confidence")
    target_resource = payload.get("target_resource")

    if not isinstance(root_cause, str) or not root_cause.strip():
        return JsonResponse(
            {"detail": "root_cause is required and must be a non-empty string"},
            status=400,
        )
    if (
        confidence is None
        or isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
    ):
        return JsonResponse(
            {"detail": "confidence is required and must be a number (0.0–1.0)"},
            status=400,
        )
    if not (0.0 <= confidence <= 1.0):
        return JsonResponse({"detail": "confidence must be between 0.0 and 1.0"}, status=400)
    if not target_resource or not isinstance(target_resource, str):
        return JsonResponse({"detail": "target_resource is required and must be a string"}, status=400)

    citations = payload.get("citations")
    if citations is None:
        citations = []  # JSON null normalizes to absent — never a stored None
    if not isinstance(citations, list):
        return JsonResponse({"detail": "citations must be a JSON array"}, status=400)

    roi = payload.get("roi")
    if roi is not None and not isinstance(roi, dict):
        return JsonResponse({"detail": "roi must be a JSON object or null"}, status=400)

    # Non-finite guard (sentinel-ops-v10 M1): json.loads accepts NaN and
    # Infinity literals, and 1e400 overflows to inf — all three sail past
    # the shape checks above and RAISE at the jsonb write on Postgres.
    # Re-serializing each field with allow_nan=False is the canonical
    # finiteness check: one ValueError catches literals and overflow
    # alike. Per-field so the 400 names the offending field.
    for field, value in (("roi", roi), ("citations", citations)):
        if value is not None:
            try:
                json.dumps(value, allow_nan=False)
            except ValueError:
                return JsonResponse(
                    {"detail": f"{field} must not contain NaN or Infinity"},
                    status=400,
                )

    # --- Length validation (sentinel-ops-v6 D4) — the limits are read from
    # the model's OWN field metadata, so view and schema cannot diverge.
    # Over-length -> 400 naming the field, never a 500: on Postgres the
    # schema limit would otherwise raise an unhandled truncation error at
    # INSERT. policy_mode is length-only (raw passthrough): an unknown
    # value within the limit is data, not an ingest failure. root_cause
    # stays unbounded (D5 — no cap, no btree over it).
    target_max = Incident._meta.get_field("target_resource").max_length
    if len(target_resource) > target_max:
        return JsonResponse(
            {"detail": f"target_resource must be at most {target_max} characters"},
            status=400,
        )
    policy_mode = payload.get("policy_mode")
    # Type gate (sentinel-ops-v10 M1): a present, non-null, non-string
    # policy_mode would fall past the isinstance guard below and be stored
    # raw — raising at the varchar write on Postgres. None/absent stays the
    # documented legacy null case; strings keep the length-only passthrough.
    if policy_mode is not None and not isinstance(policy_mode, str):
        return JsonResponse(
            {"detail": "policy_mode must be a string"},
            status=400,
        )
    if isinstance(policy_mode, str):
        mode_max = Incident._meta.get_field("policy_mode").max_length
        if len(policy_mode) > mode_max:
            return JsonResponse(
                {"detail": f"policy_mode must be at most {mode_max} characters"},
                status=400,
            )

    # --- 10-minute idempotency guard — atomic (sentinel-ops-v6 D3): the
    # check-and-create runs serialized inside the process under the module
    # lock, so two concurrent identical ingests yield exactly one incident
    # and one ledger hit. The lock spans local DB work only (see its header
    # comment); the JsonResponse builds below touch no DB and no network.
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

            # --- Create new incident ---
            incident = Incident.objects.create(
                root_cause=root_cause,
                confidence=confidence,
                citations=citations,
                dry_run_payload=payload.get("dry_run_payload", {}),
                status=Incident.Status.NEW,
                target_resource=target_resource,
                raw_log=payload.get("raw_log"),
                roi=roi,
                # sentinel-ops-v3: the policy gate's decision, stored raw. Both
                # fields are optional on the wire — absent (or null) lands as null,
                # which the dashboard renders as the clean legacy case. The enum
                # domain is documented on the model, not enforced here: an
                # unexpected mode is data, not an ingest failure.
                policy_mode=payload.get("policy_mode") or None,
                policy_reason=payload.get("policy_reason") or None,
            )

    return JsonResponse(
        {
            "id": incident.id,
            "status": incident.status,
            "root_cause": incident.root_cause,
            "target_resource": incident.target_resource,
            "confidence": incident.confidence,
            "citations": incident.citations,
            "dry_run_payload": incident.dry_run_payload,
            "raw_log": incident.raw_log,
            "roi": incident.roi,
            "created_at": incident.created_at.isoformat(),
            "duplicate": False,
        },
        status=201,
    )


@csrf_exempt
@require_http_methods(["POST"])
def update_incident_roi(request, incident_id):
    """Store the measured ROI for an ingested incident (baseline -> measured)."""
    try:
        incident = Incident.objects.get(pk=incident_id)
    except Incident.DoesNotExist:
        return JsonResponse({"detail": "Incident not found"}, status=404)

    try:
        payload = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"detail": "Invalid JSON body"}, status=400)

    if not isinstance(payload, dict) or not isinstance(payload.get("roi"), dict):
        return JsonResponse({"detail": "roi object is required"}, status=400)

    incident.roi = payload["roi"]
    incident.save(update_fields=["roi"])

    return JsonResponse({"id": incident.id, "roi": incident.roi}, status=200)


# ---------------------------------------------------------------------------
# Dashboard views
# ---------------------------------------------------------------------------

def _counts(incidents) -> dict:
    """KPI counts for the dashboard header (sentinel-ops-v6 M4): every chip
    counts something a real writer produces. `duplicate` counts the
    DuplicateHit LEDGER — absorption events, never incident rows: suppressed
    duplicates create no incident rows, which is exactly why the old
    status-count chip was permanently 0 by construction. The approved chip
    is gone: nothing writes APPROVED (decisions live on Sentinel's approval
    row, D9's no-two-writers philosophy)."""
    return {
        "total": incidents.count(),
        "new": incidents.filter(status=Incident.Status.NEW).count(),
        "executed": incidents.filter(status=Incident.Status.EXECUTED).count(),
        "duplicate": DuplicateHit.objects.count(),
    }


def _incidents_payload(incidents) -> list[dict]:
    # v8 (M9 trim, D1): the LIGHT field set only — the heavyweight raw_log
    # left the poll wire. It is served on demand through the per-incident
    # raw-log endpoint (dashboard_incident_raw_log) when the operator opens a
    # row's evidence details; the initial server-side render still carries it
    # inline (one time, _incident_row.html). The ingest response keeps raw_log
    # — only the poll payload is trimmed.
    rows = []
    for inc in incidents:
        roi = inc.roi if isinstance(inc.roi, dict) else None
        rows.append(
            {
                "id": inc.id,
                "root_cause": inc.root_cause,
                "confidence": inc.confidence,
                "status": inc.status,
                "target_resource": inc.target_resource,
                "citations": inc.citations,
                "dry_run_payload": inc.dry_run_payload,
                "roi": roi,
                # v3: the policy gate's decision, raw — null for incidents
                # ingested before v3 (the dashboard's clean legacy case).
                "policy_mode": inc.policy_mode,
                "policy_reason": inc.policy_reason,
                "created_at": inc.created_at.isoformat(),
            }
        )
    return rows


def _total_time_saved(incidents) -> float:
    """Cumulative time saved — EXECUTED outcomes only (approval-expiry-
    settlement D5). roi = null contributes 0 (never 500). A roi WITHOUT an
    ``outcome`` key is a legacy executed row and keeps counting (D4's legacy
    rule — the demo's executed incidents never stop counting). Non-executed
    outcomes contribute 0: the analysis was real (agent time stays on the
    card) but the remediation never ran, so the headline must not sum
    phantom minutes."""
    total = 0.0
    for inc in incidents:
        roi = inc.roi
        if not isinstance(roi, dict):
            continue
        outcome = roi.get("outcome")
        if outcome is not None and outcome != "executed":
            continue
        saved = roi.get("time_saved_minutes")
        if isinstance(saved, (int, float)):
            total += float(saved)
    return total


def _sentinel_target() -> str:
    """SENTINEL_URL without its scheme — the dashboard's connection pill
    names the target ("127.0.0.1:8001") without ever rendering a URL."""
    url = settings.SENTINEL_URL
    return url.split("://", 1)[-1] if "://" in url else url


@require_GET
def dashboard(request):
    """Render the incident dashboard with summary counts and incident list."""
    incidents = Incident.objects.all()

    counts = _counts(incidents)

    return render(request, "incidents/dashboard.html", {
        "incidents": incidents,
        "counts": counts,
        "total_time_saved": _total_time_saved(incidents),
        # The connection pill NAMES the Sentinel target — scheme-less, so the
        # page never carries an http(s) URL (offline-assets rule).
        "sentinel_target": _sentinel_target(),
    })


@require_GET
def dashboard_data(request):
    """Additive JSON data endpoint polled by the dashboard.

    Shape: {counts, totals: {time_saved_minutes}, incidents: [...]}.
    Incidents with roi = null contribute 0 to the cumulative total and are
    returned with roi: null — this endpoint must never 500.

    v8 (M9 trim, D1): the queryset is narrowed to the light fields the poll
    renderer reads — the heavyweight raw_log column is never loaded for the
    poll (the evidence endpoint serves it on demand). Every field the guide's
    JSON-row walkthrough documents (USER_GUIDE:100-106) stays on the wire.
    """
    incidents = Incident.objects.only(
        "id",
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
    )

    return JsonResponse(
        {
            "counts": _counts(incidents),
            "totals": {"time_saved_minutes": round(_total_time_saved(incidents), 3)},
            "incidents": _incidents_payload(incidents),
        }
    )


@require_GET
def dashboard_incident_raw_log(request, pk):
    """On-demand raw-log fetch (sentinel-ops-v8 D1) — the evidence endpoint
    behind the dashboard's evidence details, and the raw log's sole wire path
    after ingest (the poll payload dropped it).

    A missing or pruned log rides as {"raw_log": null}: the renderer treats
    null exactly as today's falsy handling (no <pre> block), so a pruned
    incident's evidence opens with an honest empty state — never "undefined"
    or a crash. The DB cannot distinguish pruned from never-present (both
    NULL), and the renderer makes no claim about which it is.
    """
    incident = Incident.objects.filter(pk=pk).first()
    if incident is None:
        return JsonResponse({"detail": "Incident not found"}, status=404)
    return JsonResponse({"raw_log": incident.raw_log})


# ---------------------------------------------------------------------------
# Incident status route (Task 5.5) — the ONLY status-write path in v2
# ---------------------------------------------------------------------------
#
# v1's approve view died here: it was keyed by incident id while the v2
# execute contract is keyed by thread_id, and nothing links the two — the
# approval queue (thread-keyed, Sentinel-fed) is the sole decision surface.
# Its optimistic mark-then-execute transition died with it: the approval
# audit lives in Sentinel's approval_requests row (D9), not in the
# incident's status field. The graph's execute_remediation node is the SOLE
# incident-status writer (D9's no-two-writers philosophy across services).


@csrf_exempt
@require_http_methods(["POST"])
def update_incident_status(request, incident_id):
    """POST api/v1/incidents/<id>/status — the guarded status route.

    The node posts its only legal body {"status": "EXECUTED"} after a real
    execution. Guards: NEW -> EXECUTED (200); already EXECUTED ->
    200 idempotent (the node may re-call on an ALREADY_SUCCEEDED operation);
    unknown id -> 404. Any other body -> 400 (this file's established
    body-guard style). The node treats any non-200 as a warning log, never a
    failure: the operation record (D14) is the authority on outcome, and a
    failed tracker display write must not fail a real execution.

    sentinel-ops-v9 (m21): the read-check-write is serialized — two layers,
    each covering what the other cannot. (1) _STATUS_LOCK (a process lock,
    mirroring _INGEST_LOCK's v6 D3 precedent): every deployment is
    single-process, and this is what makes the dev engine (SQLite) safe —
    SQLite cannot serialize read->write transactions across connections on
    its own (Django emits a deferred BEGIN; the lock-upgrade collision is
    instant and un-retried — measured), so the process lock removes the
    window within the process. (2) select_for_update inside transaction.atomic:
    a real row lock on engines that have one (Postgres), making a second
    concurrent transition wait for the first commit and take the idempotent
    branch across processes (on SQLite the FOR UPDATE clause is omitted —
    the feature flag is off, Django never raises for it, verified empirically;
    the process lock is the SQLite layer). The transition is monotonic
    (NEW -> EXECUTED), so a duplicated write converges on the same row either
    way. Response order is unchanged: 404 -> 400 -> idempotent 200 ->
    transition 200.
    """
    with _STATUS_LOCK:
        with transaction.atomic():
            try:
                incident = Incident.objects.select_for_update().get(pk=incident_id)
            except Incident.DoesNotExist:
                return JsonResponse({"detail": "Incident not found"}, status=404)

            try:
                payload = json.loads(request.body) if request.body else {}
            except (json.JSONDecodeError, ValueError):
                return JsonResponse({"detail": "Invalid JSON body"}, status=400)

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

    # Built outside both blocks (the ingest lock's own rule: the response
    # build touches no DB and no network).
    return JsonResponse({"id": incident.id, "status": incident.status}, status=200)


# ---------------------------------------------------------------------------
# Sentinel proxy layer (Task 5.5) — every dashboard action talks to Sentinel
# SERVER-SIDE through these views. The browser never fetches :8001 directly:
# the whole dashboard stays same-origin, and Sentinel's narrow CORS is NOT
# widened (a browser-side fetch would be cross-origin and would reopen
# exactly the hole M1 narrows). The 5s timeout v1 kept is kept.
# ---------------------------------------------------------------------------

# openwindow has no auth layer, so dashboard-originated decisions carry the
# design's own example identity unless the caller supplies one.
DEFAULT_OPERATOR = "dashboard"

# v4 — outbound identifier validation (spec: outbound identifier
# validation). Every caller-supplied segment interpolated into an outbound
# Sentinel URL is checked against its GENERATOR's shape before the URL is
# built: ``operation_id`` rides ``_new_id("op")`` (op-{uuid4hex}, 32 hex
# chars); ``thread_id`` rides ``_thread_id_for`` (Sentinel api.py:
# incident-{sha256[:16]}-{uuid4hex[:8]}). Malformed -> 400 naming the
# field, ZERO outbound calls — a traversal payload never reaches egress.
OPERATION_ID_RE = re.compile(r"^op-[0-9a-f]{32}$")
THREAD_ID_RE = re.compile(r"^incident-[0-9a-f]{16}-[0-9a-f]{8}$")

# v4 — the reconcile/retry action segment's policy whitelist. The proxies'
# call sites hardcode these two strings (no caller-supplied action exists
# on this surface — person-api whitelists actions on ITS side); the check
# in ``_post_operation`` pins the egress contract so a future call site
# cannot widen it by accident.
OPERATION_ACTIONS = ("reconcile", "retry")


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


def _proxy_get(path: str, params: dict | None = None, list_key: str | None = None):
    """Sentinel GET for the polling proxy views. Returns (payload, None) on
    200, else (None, error response) — the proxy surfaces the failure so the
    page can show a plain-text "unavailable — retry" line: an empty section
    and a broken poll must never look alike.

    With ``list_key`` set, the Sentinel list envelope
    ({"approvals": [...]} / {"operations": [...]}) is unwrapped to the bare
    list — the page speaks ONE vocabulary ({"items": [...]}) across all four
    feeds. A 200 with a malformed envelope is a contract violation: surface
    it as unavailable, never render it as empty."""
    try:
        with _sentinel_client() as client:
            resp = client.get(path, params=params)
    except httpx.TransportError:
        return None, JsonResponse(
            {"unavailable": True, "detail": "Sentinel unreachable"}, status=502
        )
    if resp.status_code != 200:
        return None, JsonResponse(
            {"unavailable": True, "detail": f"Sentinel returned {resp.status_code}"},
            status=502,
        )
    payload = _safe_json(resp)
    if payload is None:
        # A 200 whose body is not a JSON object (crash page, truncated
        # stream) is a contract violation — the module's own posture:
        # surface it as unavailable, never render it as empty, never 500.
        return None, JsonResponse(
            {"unavailable": True, "detail": "Malformed Sentinel response"},
            status=502,
        )
    if list_key is not None:
        items = payload.get(list_key)
        if not isinstance(items, list):
            return None, JsonResponse(
                {"unavailable": True, "detail": f"Malformed Sentinel {list_key} envelope"},
                status=502,
            )
        return items, None
    return payload, None


def _json_body(request) -> dict | None:
    """Parse a JSON object body; None when the body is absent-ish, invalid,
    or not an object (the proxies' shared 400 guard)."""
    try:
        payload = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _safe_json(resp: httpx.Response) -> dict | None:
    """Parse a response body into a JSON object, or None when the body is
    not one (sentinel-ops-v9, m19). Sentinel is another service: a crash
    page, a truncated stream, or a non-object JSON document are real
    failure modes behind a 200, and every proxy consumer here used to let
    ``resp.json()`` raise — a Django 500 from THIS view instead of an
    honest degraded response. ValueError covers httpx's JSONDecodeError
    and bad-UTF-8 decode errors (both subclass it)."""
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@require_GET
def dashboard_approvals(request):
    """GET /dashboard/approvals/ — the approval queue's feed:
    GET {sentinel}/api/v1/approvals?status=PENDING."""
    items, error = _proxy_get(
        "/api/v1/approvals", params={"status": "PENDING"}, list_key="approvals"
    )
    if error is not None:
        return error
    return JsonResponse({"items": items})


@require_GET
def dashboard_decisions(request):
    """GET /dashboard/decisions/ — decision history's feed (F2): settled
    rows only. APPROVED/AUTO_APPROVED are deliberately absent — their
    outcome is the operation's, read in the execution history."""
    items, error = _proxy_get(
        "/api/v1/approvals",
        params={"status": "REJECTED,EXPIRED,ACKNOWLEDGED"},
        list_key="approvals",
    )
    if error is not None:
        return error
    return JsonResponse({"items": items})


@require_GET
def dashboard_operations(request):
    """GET /dashboard/operations/ — reconciliation queue's feed: operations
    awaiting reconciliation (UNKNOWN). There is NO timer and no automatic
    reconcile/retry — the operator's buttons and the CLI are the only
    triggers."""
    items, error = _proxy_get(
        "/api/v1/operations", params={"status": "UNKNOWN"}, list_key="operations"
    )
    if error is not None:
        return error
    return JsonResponse({"items": items})


@require_GET
def dashboard_operations_history(request):
    """GET /dashboard/operations/history/ — execution history's feed: every
    operation, no status filter (AUTO and approved alike)."""
    items, error = _proxy_get("/api/v1/operations", list_key="operations")
    if error is not None:
        return error
    return JsonResponse({"items": items})


def _map_execute_outcome(body: dict, approved_by: str) -> dict:
    """Sentinel's six-outcome execute lifecycle -> what the dashboard shows
    (design: approve-response mapping). NO outcome writes incident status:
    the graph's execute_remediation node writes EXECUTED through the guarded
    status route (sole writer, D9) — EXECUTED here means Sentinel
    acknowledged the execution; the incident shows it after refresh."""
    status = body.get("status")
    op_status = body.get("operation_status")
    if status == "EXECUTED" and op_status in (None, "SUCCEEDED"):
        return {"ok": True, "status": status, "message": "Executed."}
    if status == "EXECUTED":  # the operation settled FAILED or UNKNOWN
        return {
            "ok": False,
            "status": status,
            "message": (
                "Execution ran but the outcome is unproven — reconciling; "
                "the reconciliation queue is where the operation can be acted on."
                if op_status == "UNKNOWN"
                else "Execution ran but FAILED — retry-eligible; the "
                "reconciliation queue is where the operation can be acted on."
            ),
        }
    if status == "REJECTED":
        return {
            "ok": False,
            "status": status,
            "message": f"rejected by {approved_by} — incident status unchanged.",
        }
    if status == "EXPIRED":
        return {
            "ok": False,
            "status": status,
            "message": "Approval expired — decision not recorded.",
        }
    if status == "ALREADY_DECIDED":
        return {
            "ok": False,
            "status": status,
            "message": "Already decided — a second decision can never land.",
        }
    if status == "NOT_FOUND":
        return {
            "ok": False,
            "status": status,
            "message": "Approval not found — nothing to decide.",
        }
    if status == "IN_PROGRESS":
        return {
            "ok": False,
            "status": status,
            "message": "Already running — no second invocation started.",
        }
    return {
        "ok": False,
        "status": status,
        "message": body.get("detail") or "Unknown Sentinel outcome.",
    }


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
    except httpx.TransportError:
        return JsonResponse(
            {
                "ok": False,
                "status": "UNREACHABLE",
                "message": "Sentinel unreachable — decision NOT recorded "
                "(no claim happened, so a retry is safe).",
            }
        )
    if resp.status_code != 200:
        # Valid requests always ride 200 (Sentinel's never-5xx posture); a
        # non-200 here is a contract violation — surface it, never guess.
        return JsonResponse(
            {
                "ok": False,
                "status": "REFUSED",
                "message": f"Sentinel refused the decision ({resp.status_code}) — "
                "decision NOT recorded.",
            }
        )
    body = _safe_json(resp)
    if body is None:
        # 200 with a body that is not the execute-outcome object: a contract
        # violation — surface it, never guess (the non-200 branch's posture).
        # The dashboard JS reads the envelope (ok + message), never an HTTP
        # error, so the honest "outcome unproven" lives HERE.
        return JsonResponse(
            {
                "ok": False,
                "status": "MALFORMED",
                "message": "Sentinel answered 200 with a malformed execute "
                "payload — outcome unproven; refresh the approvals feed.",
            }
        )
    return JsonResponse(_map_execute_outcome(body, approved_by))


@require_http_methods(["POST"])
def dashboard_acknowledge(request, thread_id):
    """POST /dashboard/approvals/<thread_id>/acknowledge/ — records that the
    operator handled the incident manually (F3: "already fixed / not worth
    it"). Posts Sentinel's AcknowledgeRequest server-side: Sentinel's
    approval row moves to ACKNOWLEDGED, the incident is left untouched (the
    same posture as reject), and no execution ever occurs for that thread.

    v4: CSRF-protected and thread_id-validated before the outbound URL is
    built (same shape check as the decision view)."""
    if not THREAD_ID_RE.match(thread_id):
        return JsonResponse(
            {"detail": "thread_id is malformed — expected incident-{16 hex}-{8 hex}"},
            status=400,
        )
    payload = _json_body(request)
    if payload is None:
        return JsonResponse({"detail": "Body must be a JSON object"}, status=400)
    acknowledged_by = payload.get("acknowledged_by") or DEFAULT_OPERATOR
    if not isinstance(acknowledged_by, str) or not (0 < len(acknowledged_by) <= 100):
        return JsonResponse(
            {"detail": "acknowledged_by must be a string of 1-100 characters"},
            status=400,
        )

    try:
        with _sentinel_client() as client:
            resp = client.post(
                f"/api/v1/approvals/{thread_id}/acknowledge",
                json={
                    "acknowledged_by": acknowledged_by,
                    "note": payload.get("note") or None,
                },
                headers=_control_headers(),
            )
    except httpx.TransportError:
        return JsonResponse(
            {
                "ok": False,
                "status": "UNREACHABLE",
                "message": "Sentinel unreachable — acknowledge NOT recorded.",
            }
        )
    if resp.status_code != 200:
        return JsonResponse(
            {
                "ok": False,
                "status": "REFUSED",
                "message": f"Sentinel refused the acknowledge ({resp.status_code}).",
            }
        )
    body = _safe_json(resp)
    if body is None:
        # 200 with a body that is not a JSON object: contract violation —
        # surface it through the envelope the JS reads, never a Django 500.
        return JsonResponse(
            {
                "ok": False,
                "status": "MALFORMED",
                "message": "Sentinel answered 200 with a malformed acknowledge "
                "payload — acknowledge NOT confirmed; refresh the approvals feed.",
            }
        )
    status = body.get("status")
    if status == "ACKNOWLEDGED":
        return JsonResponse(
            {
                "ok": True,
                "status": status,
                "message": "Acknowledged — recorded as manually handled.",
            }
        )
    return JsonResponse(
        {
            "ok": False,
            "status": status,
            "message": body.get("detail") or f"Sentinel answered {status}.",
        }
    )


def _operation_action(request):
    """The shared {operation_id} guard for the reconcile/retry proxies.
    v4: the id is validated against the generator's shape (``_new_id("op")``
    = op-{32 hex}) BEFORE any outbound call — malformed -> 400 naming the
    field, zero egress."""
    payload = _json_body(request)
    operation_id = (payload or {}).get("operation_id")
    if not isinstance(operation_id, str) or not operation_id:
        return None, JsonResponse({"detail": "operation_id is required"}, status=400)
    if not OPERATION_ID_RE.match(operation_id):
        return None, JsonResponse(
            {"detail": "operation_id is malformed — expected op-{32 hex}"},
            status=400,
        )
    return operation_id, None


def _post_operation(request, operation_id: str, action: str):
    """POST {sentinel}/api/v1/operations/{id}/{action} with the proxies'
    shared failure mapping: transport failure -> unreachable warning;
    404 -> not-found warning; 409 -> Sentinel's guard refusal as a
    plain-text warning (the stale-click path); non-200 -> refused;
    200 with a body that is not an object carrying the operation record
    -> malformed warning (both callers read ``operation`` — the guard
    lives HERE so their pass-through branch never sees a bare dict or a
    raising ``resp.json()``).

    v4: the action segment is checked against ``OPERATION_ACTIONS`` before
    egress (the call sites hardcode the two legal values — the check pins
    the contract against future widening) and the control-plane credential
    rides when configured."""
    if action not in OPERATION_ACTIONS:
        return JsonResponse(
            {"detail": f"action {action!r} is not a whitelisted operation action"},
            status=400,
        )
    try:
        with _sentinel_client() as client:
            resp = client.post(
                f"/api/v1/operations/{operation_id}/{action}",
                headers=_control_headers(),
            )
    except httpx.TransportError:
        return JsonResponse(
            {
                "ok": False,
                "status": "UNREACHABLE",
                "message": f"Sentinel unreachable — {action} NOT started.",
            }
        )
    if resp.status_code == 404:
        return JsonResponse(
            {"ok": False, "status": "NOT_FOUND", "message": "Operation not found."}
        )
    if resp.status_code == 409:
        # A stale click: Sentinel's guard refuses (e.g. the operation is no
        # longer UNKNOWN / not retry-eligible) — rendered as a plain-text
        # warning, the operation record unchanged.
        try:
            detail = resp.json().get("detail") or "Sentinel's guard refused"
        except ValueError:
            detail = "Sentinel's guard refused"
        return JsonResponse(
            {"ok": False, "status": "CONFLICT", "message": f"{action.capitalize()} refused — {detail}."}
        )
    if resp.status_code != 200:
        return JsonResponse(
            {
                "ok": False,
                "status": "REFUSED",
                "message": f"Sentinel returned {resp.status_code}.",
            }
        )
    body = _safe_json(resp)
    if body is None or not isinstance(body.get("operation"), dict):
        # Malformed 200 envelope (sentinel-ops-v9, m19): map it HERE — the
        # callers' pass-through branch (``not result.get("operation")``)
        # then only ever forwards a JsonResponse, never a bare dict that
        # would crash Django's response check with a 500.
        return JsonResponse(
            {
                "ok": False,
                "status": "MALFORMED",
                "message": f"Sentinel answered 200 with a malformed {action} "
                f"payload — {action} outcome unconfirmed; refresh the "
                "operations feed.",
            }
        )
    return body  # the 200 payload rides through (operation + verdict/attempt)


@require_http_methods(["POST"])
def dashboard_reconcile(request):
    """POST /dashboard/operations/reconcile/ — body {operation_id}; proxies
    Sentinel's operator trigger. The queue refreshes from the response: the
    verdict (applied / not_applied / unknown) and the updated operation
    status ride along. v4: CSRF-protected; operation_id validated before
    egress."""
    operation_id, error = _operation_action(request)
    if error is not None:
        return error
    result = _post_operation(request, operation_id, "reconcile")
    if not isinstance(result, dict) or not result.get("operation"):
        return result  # the failure mapping already speaks
    operation = result["operation"]
    verdict = result.get("verdict")
    return JsonResponse(
        {
            "ok": True,
            "status": verdict,
            "operation_status": operation.get("status"),
            "message": f"Reconciled — verdict {verdict}; operation now {operation.get('status')}.",
        }
    )


@require_http_methods(["POST"])
def dashboard_retry(request):
    """POST /dashboard/operations/retry/ — body {operation_id}; proxies
    Sentinel's operator trigger. The button state mirrors Sentinel's guard
    (FAILED, or UNKNOWN with a stored not_applied verdict); a stale click
    gets Sentinel's 409 as a plain-text warning. A retry that fails again is
    a 200 with the updated record, not an error. v4: CSRF-protected;
    operation_id validated before egress."""
    operation_id, error = _operation_action(request)
    if error is not None:
        return error
    result = _post_operation(request, operation_id, "retry")
    if not isinstance(result, dict) or not result.get("operation"):
        return result  # the failure mapping already speaks
    operation = result["operation"]
    attempt = result.get("attempt") or {}
    return JsonResponse(
        {
            "ok": True,
            "status": operation.get("status"),
            "attempt_status": attempt.get("status"),
            "message": (
                f"Retry ran — attempt {attempt.get('attempt_no')} settled "
                f"{attempt.get('status')}; operation now {operation.get('status')}."
            ),
        }
    )
