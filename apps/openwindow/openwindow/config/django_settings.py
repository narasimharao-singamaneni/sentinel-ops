"""
Django settings for OpenWindow — the Sentinel Ops Control Desk.

Configured for SQLite in dev/test and PostgreSQL in production.
"""

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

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

# v4 D3 — the CSRF boundary. The four browser-originated proxy views are
# CSRF-protected (their @csrf_exempt came off); the three server-to-server
# routes (ingest, ROI write-back, guarded status) keep @csrf_exempt — a
# machine caller cannot satisfy a cookie-based CSRF layer, and tokenizing
# them is D5-deferred. Middleware order is irrelevant with a single entry.
MIDDLEWARE = [
    "django.middleware.csrf.CsrfViewMiddleware",
]

def _postgres_from_url(url: str) -> dict:
    """Build a Django PostgreSQL database config from a postgres:// URL."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": parsed.path.lstrip("/"),
        "USER": parsed.username or "",
        "PASSWORD": parsed.password or "",
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 5432),
    }


# SQLite by default (local dev/unit tests); DJANGO_DB_URL switches to PostgreSQL
# (used by the no-mock live integration harness, D12).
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

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

ROOT_URLCONF = "openwindow.incidents.urls"

# Templates
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, "templates")],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
            ],
        },
    },
]

# Sentinel's base URL (Task 5.5 — THE BREAKING FLIP): every dashboard action
# (approve/reject/acknowledge, reconcile/retry) posts SERVER-SIDE to this base
# via the proxy views; the browser never talks to Sentinel directly. Replaces
# v1's SENTINEL_CALLBACK_URL, whose sole consumer was the retired approve
# view. Sentinel binds loopback (127.0.0.1:8001).
SENTINEL_URL = os.getenv("SENTINEL_URL", "http://127.0.0.1:8001")

# v4 D1 — the shared control-plane secret (same env var name Sentinel and
# person-api read). The proxy views present it as `Authorization: Bearer`
# on their MUTATOR calls to Sentinel (execute/acknowledge/reconcile/retry
# are tokened there); read-only GET feeds never carry it. Unconfigured:
# no header rides and Sentinel fail-closes its mutators — the chain stays
# closed. Read at import like every other env-backed setting here.
SENTINEL_CONTROL_TOKEN = os.getenv("SENTINEL_CONTROL_TOKEN")

# Test seam (D12 — everything a test doubles is a constructor argument, never
# a monkeypatch): a transport the Sentinel HTTP client is built with. Tests
# inject an httpx.MockTransport here via @override_settings; production
# leaves it None (real transport).
SENTINEL_HTTP_TRANSPORT = None

# Server-side timeout for every Sentinel call the proxies make (seconds).
# sentinel-ops-v9 (m24): the README documents this knob — wired to the env
# like every other env-backed setting here (default unchanged: 5.0). A
# malformed value fails loudly at settings import, same posture as
# RAW_LOG_RETENTION_DAYS below.
SENTINEL_TIMEOUT = float(os.getenv("SENTINEL_TIMEOUT", "5.0"))

# sentinel-ops-v8 (M9 retention, D2) — the opt-in raw-log retention window,
# read at import like every other env-backed setting here. The
# `prune_raw_logs` management command uses it as its default --days; unset
# with no flag, the command is inert ("retention not configured", exit 0).
# Retention destroys evidence, so it is ALWAYS explicit operator intent —
# no silent default. A malformed value fails loudly at startup (ValueError
# during settings import) rather than silently disabling retention.
_retention_raw = os.getenv("OPENWINDOW_RAW_LOG_RETENTION_DAYS", "").strip()
RAW_LOG_RETENTION_DAYS = int(_retention_raw) if _retention_raw else None
