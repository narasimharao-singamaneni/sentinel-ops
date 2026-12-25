"""URL patterns for the incidents app."""

from django.urls import path

from openwindow.incidents.views import (
    dashboard,
    dashboard_approvals,
    dashboard_acknowledge,
    dashboard_data,
    dashboard_decisions,
    dashboard_execute_decision,
    dashboard_incident_raw_log,
    dashboard_operations,
    dashboard_operations_history,
    dashboard_reconcile,
    dashboard_retry,
    health,
    ingest_incident,
    update_incident_roi,
    update_incident_status,
)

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