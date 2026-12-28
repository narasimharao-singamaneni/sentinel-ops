"""Tests for the OpenWindow dashboard, the guarded incident-status route,
and the Sentinel proxy layer (Task 5.5 — the execute-contract flip).

Zero-mock discipline (D12): every Sentinel double is an ``httpx.MockTransport``
injected through the ``SENTINEL_HTTP_TRANSPORT`` settings seam (a constructor
argument on the httpx client) — never ``unittest.mock.patch``.
"""

import json
import re
import threading

import httpx
import pytest
from django.conf import settings
from django.template.loader import get_template
from django.test import Client, override_settings

from openwindow.incidents.models import DuplicateHit, Incident

# v4 — generator-shaped identifiers (the shapes the proxy views validate):
# operation_id rides Sentinel's _new_id("op") = op-{uuid4hex}; thread_id
# rides _thread_id_for = incident-{sha256[:16]}-{uuid4hex[:8]}.
THREAD_ID = "incident-" + "0123456789abcdef" + "-" + "fedcba98"
OPERATION_ID = "op-" + "0123456789abcdef0123456789abcdef"


@pytest.fixture()
def client():
    """Django test client."""
    return Client()


@pytest.fixture()
def csrf_client():
    """Django test client WITH CSRF enforcement — the browser's posture.
    (The plain client leaves enforce_csrf_checks False, Django's default,
    so the pre-v4 tests below keep passing without a token; the CSRF
    tests here flip it explicitly.)"""
    c = Client(enforce_csrf_checks=True)
    return c


def _transport(handler):
    """httpx.MockTransport from a (request -> Response) callable, injected
    via @override_settings(SENTINEL_HTTP_TRANSPORT=...)."""
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# Dashboard — positive tests
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestDashboard:
    """Tests for GET /dashboard/."""

    def test_empty_dashboard_renders_200(self, client):
        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        assert b"OpenWindow" in resp.content
        assert b"Sentinel Ops" in resp.content

    def test_empty_dashboard_shows_zero_counts(self, client):
        resp = client.get("/dashboard/")
        assert resp.context["counts"]["total"] == 0
        assert resp.context["counts"]["new"] == 0
        assert resp.context["counts"]["executed"] == 0
        assert resp.context["counts"]["duplicate"] == 0
        # v6 (M4): the approved chip is gone — nothing writes APPROVED.
        assert "approved" not in resp.context["counts"]

    def test_dashboard_listed_incidents(self, client):
        Incident.objects.create(
            root_cause="DB pool exhaustion",
            confidence=0.92,
            target_resource="person-api-db-pool",
            status=Incident.Status.NEW,
        )
        Incident.objects.create(
            root_cause="Cache miss rate > 80%",
            confidence=0.75,
            target_resource="redis-primary",
            status=Incident.Status.EXECUTED,
        )

        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        assert resp.context["counts"]["total"] == 2
        assert resp.context["counts"]["new"] == 1
        assert resp.context["counts"]["executed"] == 1

        assert len(resp.context["incidents"]) == 2
        assert b"DB pool exhaustion" in resp.content
        assert b"Cache miss rate" in resp.content

    def test_counts_duplicate_reflects_the_ledger(self, client):
        """+v (v6 D2 / spec): the duplicates count is the DuplicateHit
        LEDGER's row count — two absorptions of one incident show 2 while
        the incident table still holds exactly one incident (no marker
        rows). The wire payload drops the approved key entirely."""
        first = Incident.objects.create(
            root_cause="DB pool exhaustion",
            confidence=0.92,
            target_resource="person-api-db-pool",
            status=Incident.Status.NEW,
        )
        DuplicateHit.objects.create(incident=first)
        DuplicateHit.objects.create(incident=first)

        resp = client.get("/dashboard/")
        assert resp.context["counts"]["duplicate"] == 2
        assert resp.context["counts"]["total"] == 1
        content = resp.content.decode()
        assert "chip-approved" not in content  # the dead chip is gone (M4)
        assert "chip-duplicate" in content

        data = client.get("/dashboard/data/").json()
        assert data["counts"]["duplicate"] == 2
        assert data["counts"]["total"] == 1
        assert "approved" not in data["counts"]


# ---------------------------------------------------------------------------
# Dashboard — negative tests
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestDashboardNegative:
    """Negative tests for dashboard."""

    def test_dashboard_post_returns_405(self, client):
        """Dashboard only accepts GET."""
        resp = client.post("/dashboard/")
        assert resp.status_code == 405

    def test_dashboard_root_alias_works(self, client):
        """GET / should also render dashboard."""
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"OpenWindow" in resp.content

    def test_retired_v1_approve_route_is_gone(self, client):
        """The v1 approve view is RETIRED by the flip: the route no longer
        exists (404), and the incident list is read-only."""
        resp = client.post("/incidents/1/approve/")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Dashboard UI polish (Task 5.3) + v2 accessibility floor (Task 5.5)
# + sentinel-ops-v3 rendering (dark Control Desk, honest ROI, policy flags)
# ---------------------------------------------------------------------------

# The v2 ROI wire shape (RoiReport.model_dump): every field the renderer
# reads, nothing the v1 renderer invented.
MEASURED_ROI = {
    "manual_base_minutes": 90.0,
    "agent_seconds": 42.5,
    "tool_seconds": 0.6,
    "approval_wait_seconds": 12.0,
    "distinct_error_signatures": 2,
    "distinct_services": 1,
    "time_saved_minutes": 89.99,
    "adjustment_factors": {
        "signature_adjustment": 15.0,
        "service_adjustment": 0.0,
        "confidence_adjustment": 6.0,
    },
    "writeback_status": "ok",
}

# A negative saved value — the sign-aware rendering case.
NEGATIVE_ROI = dict(MEASURED_ROI, time_saved_minutes=-12.5)


def _seed_rca_incident(
    roi=None,
    policy_mode=None,
    policy_reason=None,
    status=None,
    dry_run_payload=None,
):
    return Incident.objects.create(
        root_cause="DB query timeout on pg_sleep",
        confidence=0.9,
        target_resource="person-api:/test/db-delay",
        status=status or Incident.Status.NEW,
        # v2 citations: kind / ref / quote / verified — the validator sets
        # verified; the v1 trace/span/source/snippet names are dead.
        citations=[
            {
                "kind": "chunk",
                "ref": "chunk-db-latency-01",
                "quote": "504 pg_sleep exceeded",
                "verified": True,
            },
            {"kind": "trace", "ref": "a" * 32},
        ],
        dry_run_payload=(
            {"action": "reset_pool", "target_resource": "person-api:/test/db-delay", "params": {}, "fallback": False}
            if dry_run_payload is None
            else dry_run_payload
        ),
        raw_log="504 GET /test/db-delay?delay=5 database query timeout after 1.0s",
        roi=roi,
        policy_mode=policy_mode,
        policy_reason=policy_reason,
    )


@pytest.mark.django_db
class TestDashboardPolish:
    """Task 5.3 render tests + Task 5.5: queues, confirm step, same-origin."""

    def test_dashboard_200_for_empty_and_seeded(self, client):
        assert client.get("/dashboard/").status_code == 200
        _seed_rca_incident(roi=MEASURED_ROI)
        assert client.get("/dashboard/").status_code == 200

    def test_seeded_page_shows_root_cause_badge_and_roi_breakdown(self, client):
        incident = _seed_rca_incident(roi=MEASURED_ROI)

        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        content = resp.content.decode()

        assert incident.root_cause in content
        assert "person-api:/test/db-delay" in content
        # Status badge
        assert "status-NEW" in content
        # Confidence percentage
        assert "90.0%" in content
        # Expandable citations + dry-run payload — v2 citation shape:
        # kind / ref / quote / verified.
        assert "evidence &amp; dry-run" in content
        assert "chunk-db-latency-01" in content
        assert "504 pg_sleep exceeded" in content
        assert "citation-verified" in content
        assert "reset_pool" in content
        # Time-saved card: the label, the knowledge-base attribution, and
        # every v2 line — base, agent, tool, approval wait, adjustments,
        # saved.
        assert "knowledge-base baseline vs measured tool time" in content
        assert "(runbook knowledge base)" in content
        assert "90.00 min" in content  # manual base
        assert "42.5 s" in content  # agent time
        assert "0.6 s" in content  # tool time
        assert "12.0 s" in content  # approval wait
        assert "15.00 min" in content  # signature adjustment
        assert "6.00 min" in content  # confidence credit
        assert "89.99 min" in content  # time saved
        # A measured ROI incident renders no "unavailable" card
        # (the single occurrence of the phrase is the JS literal).
        assert content.count("time saved: unavailable") == 1

    def test_seeded_page_shows_total_time_saved_chip(self, client):
        _seed_rca_incident(roi=MEASURED_ROI)
        _seed_rca_incident(roi=None)

        content = client.get("/dashboard/").content.decode()
        assert "89.99" in content  # chip sums the non-null roi only

    def test_null_roi_renders_unavailable_without_error(self, client):
        _seed_rca_incident(roi=None)

        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        content = resp.content.decode()
        # The null-ROI incident renders an unavailable card in addition to
        # the JS literal: one extra occurrence of each marker per rendered
        # null-ROI incident.
        assert content.count("time saved: unavailable") == 2
        assert content.count("roi-card roi-unavailable") == 2

    def test_page_uses_no_external_assets(self, client):
        _seed_rca_incident(roi=MEASURED_ROI)
        content = client.get("/dashboard/").content.decode()
        assert "http://" not in content
        assert "https://" not in content

    def test_dashboard_queues_are_live_and_confirm_guarded(self, client):
        """Task 5.5 accessibility floor: real buttons, an inline confirm step
        with a labeled note textarea, aria-live queue containers — and NO
        window.confirm, NO direct fetch to the Sentinel port."""
        incident = _seed_rca_incident(roi=MEASURED_ROI)

        content = client.get("/dashboard/").content.decode()
        # Real <button>s (with a visible focus style in the CSS), never a
        # <div onclick> and never window.confirm.
        assert "<button" in content
        assert "window.confirm(" not in content
        # The approve confirm step carries a labeled note textarea.
        assert "<textarea" in content
        assert "Note for the decision record" in content
        # Queue containers are polite live regions.
        assert 'aria-live="polite"' in content
        # The browser never talks to Sentinel directly: every decision POST
        # is same-origin through the proxy views. The connection pill NAMES
        # the target scheme-less — the full URL never rides the page.
        assert settings.SENTINEL_URL not in content
        assert "http://" not in content

        # Without any JS interaction nothing is decided: the incident is
        # still NEW, and the v1 approve route no longer exists to decide it.
        data = client.get("/dashboard/data/").json()
        row = next(i for i in data["incidents"] if i["id"] == incident.id)
        assert row["status"] == "NEW"
        assert client.post(f"/incidents/{incident.id}/approve/").status_code == 404


# ---------------------------------------------------------------------------
# sentinel-ops-v3 — dark Control Desk, honest ROI rendering, policy flags
# ---------------------------------------------------------------------------
#
# No browser-level test infrastructure exists, so the rendering contract is
# verified at two levels (design D6): the /dashboard/data/ payload keys the
# renderers read, and the template sources themselves — which must speak the
# v2 vocabulary only. The naive substring "source" is forbidden as an
# assertion pattern: "target_resource" contains it and would false-positive.

V1_FORBIDDEN = (
    "cit.source",
    "cit.snippet",
    "runbook_class",
    "tool_time_minutes",
    "manual_estimate_minutes",
    "trace_id",
    "span_id",
)

DASHBOARD_TEMPLATES = (
    "incidents/dashboard.html",
    "incidents/_incident_row.html",
    "incidents/_incident_roi.html",
)


@pytest.mark.django_db
class TestV3DarkControlDesk:
    """Task 3.1-3.3: v2 renderers, MANUAL_REVIEW flagging, dark theme."""

    def test_dark_theme_renders_all_regions(self, client):
        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        content = resp.content.decode()
        # The token layer: a dark surface palette via CSS custom properties.
        assert ":root" in content
        assert "--bg:" in content
        assert "--surface:" in content
        # Top bar: connection pill names the target scheme-less (the full
        # URL never rides the page), health pill, cadence pill.
        target = settings.SENTINEL_URL.split("://", 1)[-1]
        assert target in content
        assert settings.SENTINEL_URL not in content
        assert "pill-connection" in content
        assert "pill-health" in content
        assert "refresh 10s" in content
        # KPI cards with sparkline containers — empty until two samples.
        # v6 (M4): total / new / executed / duplicates (ledger) / saved —
        # the approved chip is gone (nothing writes APPROVED).
        for spark in (
            "spark-total",
            "spark-new",
            "spark-executed",
            "spark-duplicate",
            "spark-saved",
        ):
            assert spark in content
        assert "spark-approved" not in content  # the dead chip's spark is gone
        assert "seedSparks()" in content  # the real first sample is the server paint
        # Filter tabs + search box (client-side partitioning).
        for tab in ("all", "pending", "auto", "history"):
            assert f'data-tab="{tab}"' in content
        assert 'id="incident-search"' in content
        assert "applyFilters()" in content
        # Drawers: toggles expose expanded state to assistive technology.
        assert 'aria-expanded="true"' in content  # reconciliation opens
        assert 'aria-expanded="false"' in content  # history drawers collapse
        assert 'aria-controls="drawer-reconcile-body"' in content
        for count in ("reconcile-count", "decision-count", "execution-count"):
            assert count in content

    def test_incident_table_is_read_only_and_partitionable(self, client):
        _seed_rca_incident(roi=MEASURED_ROI, policy_mode="AUTO")
        content = client.get("/dashboard/").content.decode()
        # The server-rendered incident rows carry no mutating control — the
        # approval queue stays the sole decision surface.
        row_template = get_template("incidents/_incident_row.html").template.source
        assert "<button" not in row_template
        # The reconciliation queue keeps its operator triggers.
        assert "action-reconcile" in content
        assert "action-retry" in content
        # Rows carry the data attributes the client-side filters partition on.
        assert 'data-policy="AUTO"' in content
        assert 'data-status="NEW"' in content
        assert "data-search=" in content

    def test_manual_review_incident_is_flagged(self, client):
        _seed_rca_incident(
            roi=MEASURED_ROI,
            policy_mode="MANUAL_REVIEW",
            policy_reason="no verified runbook citation — fail-safe manual review",
            dry_run_payload={},
        )
        content = client.get("/dashboard/").content.decode()
        # The badge is TEXT (server-rendered) — two occurrences: the initial
        # paint and the JS literal that re-renders rows on poll.
        assert content.count("MANUAL REVIEW") == 2
        assert "no verified runbook citation" in content
        # An empty payload routed to manual review says so — never a bare {}.
        assert "no remediation payload" in content
        assert '<pre class="dry-run-payload">{}</pre>' not in content

    def test_legacy_null_policy_renders_without_badge(self, client):
        _seed_rca_incident(roi=MEASURED_ROI)  # policy fields stored null

        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        content = resp.content.decode()
        # One occurrence — the JS literal only; the server paint has no badge.
        assert content.count("MANUAL REVIEW") == 1
        assert "DB query timeout on pg_sleep" in content  # row renders normally

    def test_negative_time_saved_renders_warning(self, client):
        _seed_rca_incident(roi=NEGATIVE_ROI)

        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        content = resp.content.decode()
        # Per-incident: warning class + glyph + the negative value. The
        # contiguous server-rendered markers prove the INITIAL paint is
        # sign-aware (the JS builds its classes by concatenation).
        assert '<div class="roi-line roi-saved roi-negative">' in content
        assert "-12.50 min" in content
        # Cumulative chip: warning semantics, never success color.
        assert "kpi-card kpi-saved kpi-negative" in content
        assert "&#9888;" in content

    def test_v1_field_names_never_rendered(self, client):
        _seed_rca_incident(roi=MEASURED_ROI)
        content = client.get("/dashboard/").content.decode()
        for forbidden in V1_FORBIDDEN:
            assert forbidden not in content, f"v1 field name {forbidden!r} rendered"

    def test_template_sources_speak_v2_only(self):
        """The contract is template-source level: neither renderer may read
        a v1 field name or citation accessor."""
        for name in DASHBOARD_TEMPLATES:
            source = get_template(name).template.source
            for forbidden in V1_FORBIDDEN:
                assert forbidden not in source, f"{name} still references {forbidden!r}"
            # The v2 vocabulary the renderers MUST read.
        row_source = get_template("incidents/_incident_row.html").template.source
        for accessor in (
            "inc.policy_mode",
            "inc.policy_reason",
            "cit.kind",
            "cit.ref",
            "cit.quote",
            "cit.verified",
        ):
            assert accessor in row_source, f"row template does not read {accessor!r}"
        roi_source = get_template("incidents/_incident_roi.html").template.source
        for accessor in (
            "roi.manual_base_minutes",
            "roi.agent_seconds",
            "roi.tool_seconds",
            "roi.approval_wait_seconds",
            "roi.adjustment_factors",
            "roi.time_saved_minutes",
        ):
            assert accessor in roi_source, f"ROI template does not read {accessor!r}"

    def test_payload_keys_match_template_accessors(self, client):
        """v8 (D1) splits the old contract deliberately: the poll wire
        carries the LIGHT key set the JS row renderer reads, and raw_log is
        verified through the evidence endpoint instead — "server paint and JS
        poll renderer read the same keys" is superseded (the initial server
        render keeps raw_log inline, one time; _incident_row.html untouched).
        """
        _seed_rca_incident(
            roi=MEASURED_ROI, policy_mode="MANUAL_REVIEW", policy_reason="fail-safe"
        )
        row = client.get("/dashboard/data/").json()["incidents"][0]
        for key in (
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
        ):
            assert key in row, f"wire payload is missing {key!r}"
        # v8 (M9 trim): the heavyweight raw log is NOT on the poll wire...
        assert "raw_log" not in row, "the poll wire must not carry raw_log"
        # ...it rides the evidence endpoint instead (the split's other half).
        evidence = client.get(f"/dashboard/incidents/{row['id']}/raw-log/")
        assert evidence.status_code == 200
        assert evidence.json() == {
            "raw_log": "504 GET /test/db-delay?delay=5 database query timeout after 1.0s"
        }
        roi = row["roi"]
        for key in (
            "manual_base_minutes",
            "agent_seconds",
            "tool_seconds",
            "approval_wait_seconds",
            "time_saved_minutes",
            "adjustment_factors",
        ):
            assert key in roi, f"ROI payload is missing {key!r}"
        for key in ("signature_adjustment", "service_adjustment", "confidence_adjustment"):
            assert key in roi["adjustment_factors"], f"adjustment_factors missing {key!r}"
        # And the page's JS renderer reads the same policy/ROI keys.
        content = client.get("/dashboard/").content.decode()
        for js_key in (
            "inc.policy_mode",
            "inc.policy_reason",
            "roi.manual_base_minutes",
            "roi.agent_seconds",
            "roi.tool_seconds",
            "roi.approval_wait_seconds",
            "roi.time_saved_minutes",
            "af.signature_adjustment",
            "af.service_adjustment",
            "af.confidence_adjustment",
        ):
            assert js_key in content, f"JS renderer does not read {js_key!r}"

    def test_evidence_details_fetch_raw_log_on_open(self, client):
        """v8 (D1): the poll re-render starts the raw-log block empty
        (raw-log-slot); the evidence details (<details class="citations">)
        fetch it lazily on first open, cached per row data-id. No
        browser-level infrastructure exists (the established pattern): the
        wiring is asserted on the rendered page."""
        content = client.get("/dashboard/").content.decode()
        for fragment in (
            # toggle doesn't bubble — the listener must be capture-phase.
            'document.addEventListener("toggle"',
            'details.citations',
            # the evidence endpoint, built per row id.
            '"/dashboard/incidents/"',
            '"/raw-log/"',
            # the fill target + the per-id session cache.
            "raw-log-slot",
            "rawLogCache",
        ):
            assert fragment in content, (
                f"dashboard JS lacks the lazy raw-log wiring: {fragment!r}"
            )


# ---------------------------------------------------------------------------
# sentinel-ops-v9 (m26) — ROI first-paint parity with the JS renderer
# ---------------------------------------------------------------------------
#
# The server first paint and the JS poll renderer must speak the SAME
# fallback vocabulary: a missing or null line renders "unavailable" (base
# lines, time saved) or "—" (adjustment lines) — never a blank " min"/" s"
# cell where the JS shows a token. The mechanism: Django resolves a missing
# dict key to '' (string_if_invalid), and '' passes `is not None` — the
# is_number filter is the only guard that separates missing/null from a
# real value while still rendering 0 as a measurement.

# The v1-shaped ROI (the keys v1 wrote) — every line is a missing key for
# both v2 renderers.
LEGACY_ROI = {"manual_estimate_minutes": 30, "tool_time_minutes": 2}


def _render_roi(roi, policy_mode=None, status=None):
    """Render the ROI card partial exactly as the row template includes it
    (approval-expiry-settlement 4.1: the include now also passes the
    incident's policy_mode and status for the pending-approval branch)."""
    return get_template("incidents/_incident_roi.html").render(
        {"roi": roi, "policy_mode": policy_mode, "status": status}
    )


def _roi_values(html):
    """The rendered text of every roi-value span, in document order."""
    return re.findall(r'class="roi-value"[^>]*>([^<]*)<', html)


@pytest.mark.django_db
class TestRoiFirstPaintParity:
    def test_legacy_shaped_roi_renders_fallbacks_not_blanks(self):
        html = _render_roi(LEGACY_ROI)
        assert _roi_values(html) == [
            "unavailable",
            "unavailable",
            "unavailable",
            "unavailable",
            "&mdash;",
            "&mdash;",
            "&mdash;",
            "unavailable",
        ]
        # The blank-cell signature the fix removes: a value span closing
        # right after the unit, with no number in front of it.
        assert "> min</span>" not in html
        assert "> s</span>" not in html

    def test_full_roi_renders_every_number(self):
        assert _roi_values(_render_roi(MEASURED_ROI)) == [
            "90.00 min",
            "42.5 s",
            "0.6 s",
            "12.0 s",
            "15.00 min",
            "0.00 min",
            "6.00 min",
            "89.99 min",
        ]

    def test_json_nulls_degrade_per_line(self):
        roi = dict(
            MEASURED_ROI,
            adjustment_factors={
                "signature_adjustment": None,
                "service_adjustment": None,
                "confidence_adjustment": None,
            },
            time_saved_minutes=None,
        )
        assert _roi_values(_render_roi(roi)) == [
            "90.00 min",
            "42.5 s",
            "0.6 s",
            "12.0 s",
            "&mdash;",
            "&mdash;",
            "&mdash;",
            "unavailable",
        ]

    def test_zero_is_a_measurement_and_renders(self):
        zeros = {
            "manual_base_minutes": 0,
            "agent_seconds": 0,
            "tool_seconds": 0,
            "approval_wait_seconds": 0,
            "time_saved_minutes": 0,
            "adjustment_factors": {
                "signature_adjustment": 0,
                "service_adjustment": 0,
                "confidence_adjustment": 0,
            },
        }
        assert _roi_values(_render_roi(zeros)) == [
            "0.00 min",
            "0.0 s",
            "0.0 s",
            "0.0 s",
            "0.00 min",
            "0.00 min",
            "0.00 min",
            "0.00 min",
        ]

    def test_empty_dict_roi_matches_the_js_truthy_branch(self):
        """roi={} is truthy for the JS (!roi -> the full card with every
        line falling back); the template gate is `is not None`, so the
        first paint speaks the same vocabulary."""
        assert _roi_values(_render_roi({})) == [
            "unavailable",
            "unavailable",
            "unavailable",
            "unavailable",
            "&mdash;",
            "&mdash;",
            "&mdash;",
            "unavailable",
        ]

    def test_null_roi_renders_the_unavailable_card(self):
        assert _roi_values(_render_roi(None)) == ["time saved: unavailable"]

    def test_negative_saved_keeps_warning_semantics(self):
        html = _render_roi(NEGATIVE_ROI)
        assert "roi-negative" in html
        assert "warn-glyph" in html
        assert "-12.50 min" in _roi_values(html)

    def test_dashboard_first_paint_has_no_blank_units(self, client):
        """End-to-end first paint: the dashboard HTML for a legacy-shaped
        ROI carries no blank " min"/" s" cell — the regression signature
        m26 fixed — and the fallback tokens are present."""
        _seed_rca_incident(roi=LEGACY_ROI)
        content = client.get("/dashboard/").content.decode()
        assert "> min</span>" not in content
        assert "> s</span>" not in content
        assert "unavailable" in content


# ---------------------------------------------------------------------------
# approval-expiry-settlement D4/D5 — the outcome-aware ROI card
# ---------------------------------------------------------------------------

# The five-way matrix: executed keeps the headline; the four non-executed
# outcomes replace it with the lifecycle line; outcome-absent IS executed
# (D4's legacy rule); roi-less splits into pending-approval vs unavailable.
EXECUTED_ROI = dict(MEASURED_ROI, outcome="executed")
EXPIRED_ROI = dict(MEASURED_ROI, outcome="expired")
REJECTED_ROI = dict(MEASURED_ROI, outcome="rejected")
MANUAL_REVIEW_ROI = dict(MEASURED_ROI, outcome="manual_review")
NOT_EXECUTED_ROI = dict(MEASURED_ROI, outcome="not_executed")


@pytest.mark.django_db
class TestRoiOutcomeBranches:
    def test_executed_outcome_keeps_the_savings_headline(self):
        html = _render_roi(EXECUTED_ROI)
        assert "roi-outcome" not in html
        assert "89.99 min" in _roi_values(html)

    def test_legacy_roi_without_outcome_renders_as_executed(self):
        """D4's legacy rule: a roi row with NO outcome key (written before
        this change — the demo's executed incidents) renders byte-identically
        to an explicit ``outcome: "executed"`` — headline included."""
        assert _roi_values(_render_roi(MEASURED_ROI)) == _roi_values(
            _render_roi(EXECUTED_ROI)
        )
        assert _render_roi(MEASURED_ROI) == _render_roi(EXECUTED_ROI)

    @pytest.mark.parametrize(
        ("roi", "label"),
        [
            (EXPIRED_ROI, "approval expired \u2014 not executed"),
            (REJECTED_ROI, "rejected \u2014 not executed"),
            (MANUAL_REVIEW_ROI, "manual review \u2014 not executed"),
            (NOT_EXECUTED_ROI, "not executed"),
        ],
    )
    def test_non_executed_outcome_replaces_the_headline(self, roi, label):
        """D5: the lifecycle line replaces the savings HEADLINE; agent time
        stays visible (that work was real) and the savings number itself
        never renders — no phantom minutes celebrated."""
        html = _render_roi(roi)
        assert "roi-outcome" in html
        assert label in html
        assert "time saved" not in html  # the headline is suppressed
        assert "89.99" not in html  # the number is not rendered either
        # The audit-trail lines survive: the work's real cost is on the card.
        values = _roi_values(html)
        assert "42.5 s" in values  # agent time kept
        assert "90.00 min" in values  # manual base kept

    def test_unknown_outcome_renders_the_raw_string(self):
        """A future outcome the labels don't know yet renders its raw value —
        never a blank, never a wrong label."""
        html = _render_roi(dict(MEASURED_ROI, outcome="quantum_resolved"))
        assert "quantum_resolved" in html
        assert "time saved" not in html

    def test_roi_less_approval_required_renders_pending_message(self):
        """No ROI + APPROVAL_REQUIRED + not executed: the incident awaits a
        decision — the pending message, not the 'unavailable' measurement
        story. (The card reuses the muted roi-unavailable CSS class; the
        assertion is on the displayed text, not the class name.)"""
        html = _render_roi(None, policy_mode="APPROVAL_REQUIRED", status="NEW")
        assert "pending approval" in html
        assert "no decision yet" in html
        assert "time saved: unavailable" not in html

    def test_roi_less_executed_approval_falls_back_to_unavailable(self):
        """APPROVAL_REQUIRED + EXECUTED with no roi is not pending — the
        defensive fallback keeps 'unavailable'."""
        html = _render_roi(None, policy_mode="APPROVAL_REQUIRED", status="EXECUTED")
        assert "time saved: unavailable" in html
        assert "pending approval" not in html

    def test_roi_less_legacy_incident_keeps_unavailable(self):
        """No policy (pre-v3 incident) or MANUAL_REVIEW policy: the
        unchanged 'unavailable' card — the pending branch is approval-only."""
        assert _roi_values(_render_roi(None)) == ["time saved: unavailable"]
        assert _roi_values(
            _render_roi(None, policy_mode="MANUAL_REVIEW", status="NEW")
        ) == ["time saved: unavailable"]

    def test_dashboard_first_paint_outcome_line_end_to_end(self, client):
        """The full page: an expired-outcome incident (the sweep's write-back
        shape — NEW status, ROI stamped, no savings) renders the lifecycle
        line and no 'time saved' headline for that row."""
        _seed_rca_incident(
            roi=EXPIRED_ROI, policy_mode="APPROVAL_REQUIRED",
            policy_reason="reset_pool is high risk",
        )
        content = client.get("/dashboard/").content.decode()
        assert "approval expired" in content
        assert "roi-outcome" in content


# ---------------------------------------------------------------------------
# Guarded incident-status route — POST api/v1/incidents/<id>/status
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestIncidentStatusRoute:
    """The graph's execute node is the sole incident-status writer; the route
    accepts exactly one legal body {"status": "EXECUTED"}."""

    def _post(self, client, incident_id, body=b'{"status": "EXECUTED"}'):
        return client.post(
            f"/api/v1/incidents/{incident_id}/status",
            data=body,
            content_type="application/json",
        )

    def test_new_incident_moves_to_executed(self, client):
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.NEW,
        )
        resp = self._post(client, incident.id)
        assert resp.status_code == 200
        assert resp.json()["status"] == "EXECUTED"
        incident.refresh_from_db()
        assert incident.status == Incident.Status.EXECUTED

    def test_already_executed_is_idempotent(self, client):
        """The node may re-call after an ALREADY_SUCCEEDED short circuit."""
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.EXECUTED,
        )
        resp = self._post(client, incident.id)
        assert resp.status_code == 200
        assert resp.json()["status"] == "EXECUTED"

    def test_unknown_incident_is_404(self, client):
        resp = self._post(client, 99999)
        assert resp.status_code == 404

    def test_non_executed_body_is_refused_with_400(self, client):
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.NEW,
        )
        resp = self._post(client, incident.id, b'{"status": "REJECTED"}')
        assert resp.status_code == 400
        incident.refresh_from_db()
        assert incident.status == Incident.Status.NEW

    def test_malformed_json_is_refused_with_400(self, client):
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.NEW,
        )
        resp = self._post(client, incident.id, b"not json at all")
        assert resp.status_code == 400

    def test_empty_body_is_refused_with_400(self, client):
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.NEW,
        )
        resp = self._post(client, incident.id, b"")
        assert resp.status_code == 400

    def test_get_is_405(self, client):
        resp = client.get("/api/v1/incidents/1/status")
        assert resp.status_code == 405


@pytest.mark.django_db(transaction=True)
class TestIncidentStatusConcurrency:
    """sentinel-ops-v9 (m21): the read-check-write is serialized — two
    layers, each covering what the other cannot. _STATUS_LOCK (process
    lock, mirroring _INGEST_LOCK): SQLite cannot serialize read->write
    transactions across connections on its own (Django emits a deferred
    BEGIN; the lock-upgrade collision is instant and un-retried), so the
    process lock is what keeps the dev engine deterministic.
    select_for_update inside transaction.atomic: a real row lock on
    Postgres, covering multi-process deployments. Either way: every
    concurrent EXECUTED post lands 200 on the monotonic transition, the row
    settles EXECUTED exactly once, and no Django 500 escapes."""

    def test_concurrent_executed_posts_all_land_200(self):
        # transaction=True: worker threads commit on their own connections,
        # outside the per-test rollback — the suite flushes the tables after
        # the test instead, so nothing leaks into later tests (the ingest
        # concurrency test's pattern).
        incident = Incident.objects.create(
            root_cause="CPU saturation", confidence=0.9,
            target_resource="worker-1", status=Incident.Status.NEW,
        )
        workers = 8
        barrier = threading.Barrier(workers)
        results = []
        results_lock = threading.Lock()

        def worker():
            from django.db import connection as db_connection

            client = Client()
            try:
                barrier.wait()  # every thread posts at the same instant
                response = client.post(
                    f"/api/v1/incidents/{incident.id}/status",
                    data=b'{"status": "EXECUTED"}',
                    content_type="application/json",
                )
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
        assert all(r.status_code == 200 for r in results), [
            (r.status_code, r.content) for r in results
        ]
        assert all(r.json()["status"] == "EXECUTED" for r in results)

        incident.refresh_from_db()
        assert incident.status == Incident.Status.EXECUTED


# ---------------------------------------------------------------------------
# Proxy GETs — the polling feeds
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestProxyGETs:
    """Each proxy unwraps Sentinel's list envelope to {"items": [...]} and
    surfaces failures as 502 {"unavailable": true} — an empty section and a
    broken poll must never look alike."""

    def test_approvals_feed_queries_pending_and_unwraps(self, client):
        captured = {}

        def handler(request):
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"approvals": [{"thread_id": "t-1"}]})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/approvals/")

        assert resp.status_code == 200
        assert resp.json() == {"items": [{"thread_id": "t-1"}]}
        assert captured["params"]["status"] == "PENDING"

    def test_decisions_feed_queries_settled_statuses(self, client):
        captured = {}

        def handler(request):
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"approvals": []})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/decisions/")

        assert resp.status_code == 200
        assert captured["params"]["status"] == "REJECTED,EXPIRED,ACKNOWLEDGED"

    def test_reconcile_feed_queries_unknown_operations(self, client):
        captured = {}

        def handler(request):
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"operations": []})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/operations/")

        assert resp.status_code == 200
        assert captured["params"]["status"] == "UNKNOWN"

    def test_history_feed_has_no_status_filter(self, client):
        captured = {}

        def handler(request):
            captured["params"] = dict(request.url.params)
            return httpx.Response(
                200, json={"operations": [{"operation_id": "op-1"}, {"operation_id": "op-2"}]}
            )

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/operations/history/")

        assert resp.status_code == 200
        assert len(resp.json()["items"]) == 2
        assert "status" not in captured["params"]

    def test_transport_failure_renders_unavailable_502(self, client):
        def handler(request):
            raise httpx.ConnectError("connection refused")

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/approvals/")

        assert resp.status_code == 502
        body = resp.json()
        assert body["unavailable"] is True
        assert "unreachable" in body["detail"]

    def test_sentinel_500_renders_unavailable_502(self, client):
        def handler(request):
            return httpx.Response(500, json={"detail": "boom"})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/operations/")

        assert resp.status_code == 502
        assert resp.json()["unavailable"] is True

    def test_malformed_envelope_renders_unavailable_not_empty(self, client):
        """A 200 without the list key is a contract violation: surface it as
        unavailable, never render it as an empty queue."""
        def handler(request):
            return httpx.Response(200, json={"unexpected": "shape"})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/approvals/")

        assert resp.status_code == 502
        assert resp.json()["unavailable"] is True

    def test_non_json_200_body_renders_unavailable_not_500(self, client):
        """sentinel-ops-v9 (m19): a 200 whose body is not JSON at all (a
        crash page, a truncated stream) used to raise JSONDecodeError out of
        resp.json() — a Django 500 from the proxy itself. It surfaces as
        the established 502 unavailable instead."""
        def handler(request):
            return httpx.Response(200, text="<html><body>boom</body></html>")

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/approvals/")

        assert resp.status_code == 502
        assert resp.json()["unavailable"] is True

    def test_non_object_200_body_renders_unavailable(self, client):
        """Valid JSON that is not an object (a bare list) is the same
        contract violation as a crash page — the feed guard accepts objects
        only."""
        def handler(request):
            return httpx.Response(200, json=[1, 2, 3])

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = client.get("/dashboard/operations/history/")

        assert resp.status_code == 502
        assert resp.json()["unavailable"] is True


# ---------------------------------------------------------------------------
# Decision proxy — POST /dashboard/approvals/<thread>/decision/
# ---------------------------------------------------------------------------

def _post_decision(client, handler, thread=THREAD_ID, body=None):
    """POST the decision proxy with a recording MockTransport; returns
    (response, the Sentinel request the proxy actually sent)."""
    captured = []

    def recording(request):
        captured.append(request)
        return handler(request)

    with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(recording)):
        resp = client.post(
            f"/dashboard/approvals/{thread}/decision/",
            data=json.dumps(body if body is not None else {"approved": True}),
            content_type="application/json",
        )
    return resp, (captured[0] if captured else None)


@pytest.mark.django_db
class TestDecisionMapping:
    """The six Sentinel execute outcomes mapped to plain text; NO mapping
    outcome writes incident status (the graph writes EXECUTED through the
    guarded route, sole writer)."""

    def _sentinel(self, status, **extra):
        body = {"thread_id": THREAD_ID, "status": status, **extra}
        return lambda request: httpx.Response(200, json=body)

    def test_executed_succeeded_is_success(self, client):
        resp, sent = _post_decision(
            client, self._sentinel("EXECUTED", operation_status="SUCCEEDED")
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "EXECUTED"
        assert data["message"] == "Executed."
        # The proxy builds the v2 execute body server-side.
        assert json.loads(sent.content) == {
            "thread_id": THREAD_ID,
            "approved": True,
            "approved_by": "dashboard",
            "note": None,
        }

    def test_executed_with_note_and_operator_rides_through(self, client):
        resp, sent = _post_decision(
            client,
            self._sentinel("EXECUTED", operation_status="SUCCEEDED"),
            body={"approved": True, "approved_by": "alice", "note": "looks safe"},
        )
        assert resp.json()["ok"] is True
        assert json.loads(sent.content)["approved_by"] == "alice"
        assert json.loads(sent.content)["note"] == "looks safe"

    def test_executed_unknown_points_at_reconciliation(self, client):
        resp, _ = _post_decision(
            client, self._sentinel("EXECUTED", operation_status="UNKNOWN")
        )
        data = resp.json()
        assert data["ok"] is False
        assert "reconciling" in data["message"]
        assert "reconciliation queue" in data["message"]

    def test_executed_failed_points_at_reconciliation(self, client):
        resp, _ = _post_decision(
            client, self._sentinel("EXECUTED", operation_status="FAILED")
        )
        data = resp.json()
        assert data["ok"] is False
        assert "FAILED" in data["message"]

    def test_rejected_names_the_decider(self, client):
        resp, _ = _post_decision(
            client, self._sentinel("REJECTED"), body={"approved": False, "approved_by": "alice"}
        )
        data = resp.json()
        assert data["ok"] is False
        assert data["message"] == "rejected by alice — incident status unchanged."

    def test_expired_warning(self, client):
        resp, _ = _post_decision(client, self._sentinel("EXPIRED"))
        data = resp.json()
        assert data["ok"] is False
        assert "expired" in data["message"]

    def test_already_decided_warning(self, client):
        resp, _ = _post_decision(client, self._sentinel("ALREADY_DECIDED"))
        data = resp.json()
        assert data["ok"] is False
        assert "Already decided" in data["message"]

    def test_not_found_warning(self, client):
        resp, _ = _post_decision(client, self._sentinel("NOT_FOUND"))
        data = resp.json()
        assert data["ok"] is False
        assert "not found" in data["message"]

    def test_in_progress_warning(self, client):
        resp, _ = _post_decision(client, self._sentinel("IN_PROGRESS"))
        data = resp.json()
        assert data["ok"] is False
        assert "Already running" in data["message"]

    def test_transport_failure_says_decision_not_recorded(self, client):
        def handler(request):
            raise httpx.ConnectError("connection refused")

        resp, _ = _post_decision(client, handler)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "UNREACHABLE"
        assert "Sentinel unreachable — decision NOT recorded" in data["message"]

    def test_sentinel_non_200_is_surfaced_as_refused(self, client):
        def handler(request):
            return httpx.Response(422, json={"detail": "schema"})

        resp, _ = _post_decision(client, handler)
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "REFUSED"
        assert "decision NOT recorded" in data["message"]

    def test_missing_approved_field_is_400(self, client):
        def handler(request):  # pragma: no cover — must never be reached
            raise AssertionError("proxy must not call Sentinel on a bad body")

        resp, _ = _post_decision(client, handler, body={"note": "no approved field"})
        assert resp.status_code == 400

    def test_non_bool_approved_is_400(self, client):
        def handler(request):  # pragma: no cover
            raise AssertionError("proxy must not call Sentinel on a bad body")

        resp, _ = _post_decision(client, handler, body={"approved": "yes"})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Acknowledge proxy — POST /dashboard/approvals/<thread>/acknowledge/
# ---------------------------------------------------------------------------

def _post_acknowledge(client, handler, thread=THREAD_ID, body=None):
    captured = []

    def recording(request):
        captured.append(request)
        return handler(request)

    with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(recording)):
        resp = client.post(
            f"/dashboard/approvals/{thread}/acknowledge/",
            data=json.dumps(body if body is not None else {}),
            content_type="application/json",
        )
    return resp, (captured[0] if captured else None)


@pytest.mark.django_db
class TestAcknowledgeMapping:
    def test_acknowledged_is_success(self, client):
        resp, sent = _post_acknowledge(
            client, lambda request: httpx.Response(200, json={"status": "ACKNOWLEDGED"})
        )
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "ACKNOWLEDGED"
        # Sentinel's AcknowledgeRequest shape, with the default operator.
        assert json.loads(sent.content) == {
            "acknowledged_by": "dashboard",
            "note": None,
        }

    def test_already_decided_rides_detail(self, client):
        resp, _ = _post_acknowledge(
            client,
            lambda request: httpx.Response(
                200,
                json={"status": "ALREADY_DECIDED", "detail": "approval already EXECUTED"},
            ),
        )
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "ALREADY_DECIDED"
        assert "already EXECUTED" in data["message"]

    def test_transport_failure_says_not_recorded(self, client):
        def handler(request):
            raise httpx.ConnectError("connection refused")

        resp, _ = _post_acknowledge(client, handler)
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "UNREACHABLE"
        assert "acknowledge NOT recorded" in data["message"]

    def test_missing_body_is_400(self, client):
        resp = client.post(
            f"/dashboard/approvals/{THREAD_ID}/acknowledge/",
            data=b"not json",
            content_type="application/json",
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Reconcile / retry proxies — POST /dashboard/operations/{action}/
# ---------------------------------------------------------------------------

def _post_operation(client, action, handler, body=None):
    with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
        resp = client.post(
            f"/dashboard/operations/{action}/",
            data=json.dumps(body if body is not None else {"operation_id": OPERATION_ID}),
            content_type="application/json",
        )
    return resp


@pytest.mark.django_db
class TestOperationActions:
    def test_reconcile_success_maps_verdict(self, client):
        def handler(request):
            assert request.url.path == f"/api/v1/operations/{OPERATION_ID}/reconcile"
            return httpx.Response(
                200,
                json={
                    "operation": {"operation_id": OPERATION_ID, "status": "SUCCEEDED"},
                    "verdict": "applied",
                    "evidence": {},
                    "reconciled_at": "2026-12-08T14:32:15.123Z",
                },
            )

        resp = _post_operation(client, "reconcile", handler)
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "applied"
        assert data["operation_status"] == "SUCCEEDED"
        assert "verdict applied" in data["message"]

    def test_retry_success_maps_attempt(self, client):
        def handler(request):
            assert request.url.path == f"/api/v1/operations/{OPERATION_ID}/retry"
            return httpx.Response(
                200,
                json={
                    "operation": {"operation_id": OPERATION_ID, "status": "FAILED"},
                    "attempt": {"attempt_no": 2, "status": "FAILED"},
                },
            )

        resp = _post_operation(client, "retry", handler)
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "FAILED"
        assert data["attempt_status"] == "FAILED"
        assert "attempt 2 settled FAILED" in data["message"]

    def test_stale_click_409_renders_plain_text_warning(self, client):
        def handler(request):
            return httpx.Response(
                409, json={"detail": "operation is no longer UNKNOWN"}
            )

        resp = _post_operation(client, "retry", handler)
        assert resp.status_code == 200  # the proxy always answers 200 JSON
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "CONFLICT"
        assert "no longer UNKNOWN" in data["message"]

    def test_unknown_operation_404(self, client):
        def handler(request):
            return httpx.Response(404, json={"detail": "not found"})

        resp = _post_operation(client, "reconcile", handler)
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "NOT_FOUND"

    def test_transport_failure_says_action_not_started(self, client):
        def handler(request):
            raise httpx.ConnectError("connection refused")

        resp = _post_operation(client, "reconcile", handler)
        data = resp.json()
        assert data["ok"] is False
        assert data["status"] == "UNREACHABLE"
        assert "reconcile NOT started" in data["message"]

    def test_missing_operation_id_is_400(self, client):
        def handler(request):  # pragma: no cover
            raise AssertionError("proxy must not call Sentinel on a bad body")

        resp = _post_operation(client, "retry", handler, body={})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# v4 Task 3.1 — the CSRF boundary on the four browser-originated proxies
# ---------------------------------------------------------------------------
#
# The plain ``client`` fixture leaves enforce_csrf_checks False (Django's
# default for the test client), which is why every pre-v4 POST test above
# passes without a token. The ``csrf_client`` fixture flips enforcement on
# — the browser's real posture — and these tests verify both halves of the
# spec scenario: a CSRF-less POST to a proxy view is 403 with ZERO outbound
# Sentinel calls, and the real handshake (fetch the page, take the
# csrftoken cookie, send it as X-CSRFToken) passes.

@pytest.mark.django_db
class TestCSRFProtection:
    """The four proxy views are CSRF-protected; the three server-to-server
    routes keep their exemption."""

    PROXY_POSTS = (
        # (url, json body) — one per browser-originated proxy view.
        (f"/dashboard/approvals/{THREAD_ID}/decision/", {"approved": True}),
        (f"/dashboard/approvals/{THREAD_ID}/acknowledge/", {}),
        ("/dashboard/operations/reconcile/", {"operation_id": OPERATION_ID}),
        ("/dashboard/operations/retry/", {"operation_id": OPERATION_ID}),
    )

    def test_csrfless_proxy_post_is_403_with_zero_outbound(self, csrf_client):
        """Spec scenario 'Cross-site POST is rejected': no CSRF token ->
        403, and the outbound-call spy stays at zero — the middleware
        rejects BEFORE the view runs, so no Sentinel call is ever made."""
        for url, body in self.PROXY_POSTS:
            sent = []

            def handler(request, _sent=sent):
                _sent.append(request)
                return httpx.Response(200, json={})

            with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
                resp = csrf_client.post(
                    url, data=json.dumps(body), content_type="application/json"
                )
            assert resp.status_code == 403, url
            assert sent == [], f"{url} made an outbound call without a CSRF token"

    def test_dashboard_cookie_handshake_passes(self, csrf_client):
        """Spec scenario 'Dashboard mutating POST passes': the real
        handshake — fetch the dashboard page (the server seeds the
        csrftoken cookie), read the cookie, ride it as X-CSRFToken. The
        proxy forwards the decision and the outcome is recorded."""
        page = csrf_client.get("/dashboard/")
        assert page.status_code == 200
        token = csrf_client.cookies["csrftoken"].value
        assert token  # the cookie was seeded by the rendered csrf token

        sent = []

        def handler(request):
            sent.append(request)
            return httpx.Response(
                200,
                json={"thread_id": THREAD_ID, "status": "REJECTED"},
            )

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = csrf_client.post(
                f"/dashboard/approvals/{THREAD_ID}/decision/",
                data=json.dumps({"approved": False}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=token,
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is False  # the decision was forwarded
        assert len(sent) == 1

    def test_wrong_csrf_token_is_403_with_zero_outbound(self, csrf_client):
        csrf_client.get("/dashboard/")  # seed the cookie
        sent = []

        def handler(request, _sent=sent):
            _sent.append(request)
            return httpx.Response(200, json={})

        with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
            resp = csrf_client.post(
                "/dashboard/operations/retry/",
                data=json.dumps({"operation_id": OPERATION_ID}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN="f" * 64,  # well-formed but wrong
            )
        assert resp.status_code == 403
        assert sent == []

    def test_server_to_server_routes_stay_exempt(self, csrf_client):
        """Spec scenario 'Server-to-server routes are unchanged': Sentinel's
        machine POSTs (ingest, ROI write-back, guarded status) carry no CSRF
        token and keep working exactly as before — @csrf_exempt stays on
        these three."""
        # ingest
        resp = csrf_client.post(
            "/api/v1/incidents",
            data=json.dumps(
                {
                    "root_cause": "CSRF-free machine ingest",
                    "confidence": 0.9,
                    "target_resource": "person-api",
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 201
        incident_id = resp.json()["id"]

        # ROI write-back
        resp = csrf_client.post(
            f"/api/v1/incidents/{incident_id}/roi",
            data=json.dumps({"roi": MEASURED_ROI}),
            content_type="application/json",
        )
        assert resp.status_code == 200

        # guarded status route
        resp = csrf_client.post(
            f"/api/v1/incidents/{incident_id}/status",
            data=b'{"status": "EXECUTED"}',
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert Incident.objects.get(pk=incident_id).status == Incident.Status.EXECUTED

    def test_dashboard_page_seeds_the_csrf_cookie(self, client):
        """The hidden csrf-token form renders -> the cookie rides the page
        response (the JS reads it from document.cookie)."""
        resp = client.get("/dashboard/")
        assert resp.status_code == 200
        assert "csrftoken" in resp.cookies
        assert b"csrfmiddlewaretoken" in resp.content


# ---------------------------------------------------------------------------
# v4 Task 3.2 — outbound identifier validation before egress
# ---------------------------------------------------------------------------
#
# Every caller-supplied segment interpolated into an outbound Sentinel URL
# is checked against its generator's shape BEFORE the URL is built. The
# outbound-call spy (a recording MockTransport) must stay at zero on every
# rejection — a traversal payload never reaches egress.

@pytest.mark.django_db
class TestIdentifierValidation:
    @staticmethod
    def _spy():
        sent = []

        def handler(request, _sent=sent):
            _sent.append(request)
            return httpx.Response(200, json={})

        return handler, sent

    @pytest.mark.parametrize(
        "bad_op_id",
        [
            "../../evil",  # the spec's traversal payload
            "op-",  # empty suffix
            "op-ZZZZ",  # non-hex
            "op-0123",  # too short (generator shape is 32 hex)
            "OP-" + "0" * 32,  # wrong prefix case
            "op-" + "0" * 31 + "g",  # one non-hex char
            "",  # empty string
        ],
    )
    def test_malformed_operation_id_is_400_with_zero_outbound(
        self, client, bad_op_id
    ):
        """Spec scenario 'Path injection is rejected before egress' — for
        BOTH operation-keyed proxies (reconcile and retry)."""
        for action in ("reconcile", "retry"):
            handler, sent = self._spy()
            with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
                resp = client.post(
                    f"/dashboard/operations/{action}/",
                    data=json.dumps({"operation_id": bad_op_id}),
                    content_type="application/json",
                )
            assert resp.status_code == 400, f"{action} / {bad_op_id!r}"
            assert "operation_id" in resp.json()["detail"]  # names the field
            assert sent == [], f"{action} egressed with operation_id {bad_op_id!r}"

    @pytest.mark.parametrize(
        "bad_thread_id",
        [
            "thread-1",  # the pre-v4 test id — not the generator shape
            "incident-0123456789abcdef",  # missing uuid suffix
            "incident-0123456789ABCDEF-fedcba98",  # upper-case hex
            "incident-0123456789abcdef-fedcba987",  # suffix too long
            "incident-0123456789abcdef-fedcba9!",  # non-hex char
        ],
    )
    def test_malformed_thread_id_is_400_with_zero_outbound(
        self, client, bad_thread_id
    ):
        """thread_id rides the URL path; the views validate it against the
        generator's shape before building the outbound URL. (Slash-bearing
        traversal never routes at all — the <str:> converter refuses it —
        so the reachable malformed shapes are what this parametrizes.)"""
        for view in ("decision", "acknowledge"):
            handler, sent = self._spy()
            with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
                resp = client.post(
                    f"/dashboard/approvals/{bad_thread_id}/{view}/",
                    data=json.dumps({"approved": True} if view == "decision" else {}),
                    content_type="application/json",
                )
            assert resp.status_code == 400, f"{view} / {bad_thread_id!r}"
            assert "thread_id" in resp.json()["detail"]  # names the field
            assert sent == [], f"{view} egressed with thread_id {bad_thread_id!r}"

    def test_valid_generator_shaped_ids_pass(self, client):
        """Spec scenario 'Well-formed identifiers pass': the proxy forwards
        the call (one outbound per view)."""
        for url, body in (
            (f"/dashboard/approvals/{THREAD_ID}/decision/", {"approved": True}),
            (f"/dashboard/approvals/{THREAD_ID}/acknowledge/", {}),
            ("/dashboard/operations/reconcile/", {"operation_id": OPERATION_ID}),
            ("/dashboard/operations/retry/", {"operation_id": OPERATION_ID}),
        ):
            sent = []

            def handler(request, _sent=sent):
                _sent.append(request)
                # Sentinel-shaped 200 per egress target — the proxies pass
                # these payloads through their mapping.
                if "/operations/" in request.url.path:
                    return httpx.Response(
                        200,
                        json={
                            "operation": {
                                "operation_id": OPERATION_ID,
                                "status": "SUCCEEDED",
                            },
                            "verdict": "applied",
                        },
                    )
                if request.url.path.endswith("/acknowledge"):
                    return httpx.Response(200, json={"status": "ACKNOWLEDGED"})
                return httpx.Response(
                    200, json={"thread_id": THREAD_ID, "status": "REJECTED"}
                )

            with override_settings(SENTINEL_HTTP_TRANSPORT=_transport(handler)):
                resp = client.post(
                    url, data=json.dumps(body), content_type="application/json"
                )
            assert resp.status_code == 200, url
            assert len(sent) == 1, url  # forwarded, exactly once


# ---------------------------------------------------------------------------
# v4 D1 — the proxies present the control-plane token on mutator calls
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestControlTokenForwarding:
    """Design's wire (PX -->|Bearer| MUT): when SENTINEL_CONTROL_TOKEN is
    configured the proxy POSTs ride Authorization: Bearer; the read-only
    GET feeds never carry it (Sentinel's GETs never consult the token)."""

    def test_proxy_mutator_posts_carry_bearer_when_configured(self, client):
        sent = []

        def handler(request, _sent=sent):
            _sent.append(request)
            return httpx.Response(200, json={"status": "ACKNOWLEDGED"})

        with override_settings(
            SENTINEL_HTTP_TRANSPORT=_transport(handler),
            SENTINEL_CONTROL_TOKEN="shared-secret",
        ):
            resp = client.post(
                f"/dashboard/approvals/{THREAD_ID}/acknowledge/",
                data=json.dumps({}),
                content_type="application/json",
            )
        assert resp.status_code == 200
        assert sent[0].headers.get("authorization") == "Bearer shared-secret"

    def test_proxy_posts_carry_no_header_when_unconfigured(self, client):
        sent = []

        def handler(request, _sent=sent):
            _sent.append(request)
            return httpx.Response(200, json={"status": "ACKNOWLEDGED"})

        with override_settings(
            SENTINEL_HTTP_TRANSPORT=_transport(handler),
            SENTINEL_CONTROL_TOKEN=None,
        ):
            resp = client.post(
                f"/dashboard/approvals/{THREAD_ID}/acknowledge/",
                data=json.dumps({}),
                content_type="application/json",
            )
        assert resp.status_code == 200
        assert sent[0].headers.get("authorization") is None

    def test_read_feeds_never_carry_the_token(self, client):
        """GET polls never consult (or carry) the token — configured or
        not, the wire is unchanged."""
        sent = []

        def handler(request, _sent=sent):
            _sent.append(request)
            return httpx.Response(200, json={"approvals": []})

        with override_settings(
            SENTINEL_HTTP_TRANSPORT=_transport(handler),
            SENTINEL_CONTROL_TOKEN="shared-secret",
        ):
            resp = client.get("/dashboard/approvals/")
        assert resp.status_code == 200
        assert sent[0].headers.get("authorization") is None


# ---------------------------------------------------------------------------
# sentinel-ops-v9 (m19) — malformed 200 bodies on the mutator proxies
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestMalformedSentinelBodies:
    """A 200 whose body is not the promised JSON object used to raise out
    of resp.json() — a Django 500 from the proxy. Every mutator now maps it
    through its established envelope (the dashboard JS reads only ok and
    message), honest about what is and is not confirmed."""

    def test_decision_malformed_body_is_unproven(self, client):
        resp, _ = _post_decision(
            client, lambda request: httpx.Response(200, text="not json")
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert "malformed execute" in data["message"]
        assert "outcome unproven" in data["message"]

    def test_decision_non_object_body_is_unproven(self, client):
        resp, _ = _post_decision(
            client, lambda request: httpx.Response(200, json=["EXECUTED"])
        )
        data = resp.json()
        assert data["ok"] is False
        assert "outcome unproven" in data["message"]

    def test_acknowledge_malformed_body_is_not_confirmed(self, client):
        resp, _ = _post_acknowledge(
            client, lambda request: httpx.Response(200, text="<html>boom</html>")
        )
        data = resp.json()
        assert data["ok"] is False
        assert "acknowledge NOT confirmed" in data["message"]

    def test_reconcile_malformed_body_is_unconfirmed(self, client):
        resp = _post_operation(
            client, "reconcile", lambda request: httpx.Response(200, text="")
        )
        data = resp.json()
        assert data["ok"] is False
        assert "malformed reconcile" in data["message"]
        assert "unconfirmed" in data["message"]

    def test_operation_object_without_operation_is_unconfirmed(self, client):
        """The 200 payload must carry the operation record — both callers
        read it. A dict without it is a malformed envelope, mapped inside
        _post_operation so the callers' pass-through branch never returns a
        bare dict (which would crash Django's response check with a 500)."""
        resp = _post_operation(
            client,
            "retry",
            lambda request: httpx.Response(200, json={"attempt": {"attempt_no": 2}}),
        )
        data = resp.json()
        assert data["ok"] is False
        assert "malformed retry" in data["message"]