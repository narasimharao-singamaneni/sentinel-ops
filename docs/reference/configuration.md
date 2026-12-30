# Configuration Reference

Three services, three configuration mechanisms — and one env var (`SENTINEL_CONTROL_TOKEN`) that all three read through different doors. This reference is the complete knob inventory, transcribed from the settings modules; the launch commands that bind ports are in [scripts-and-operations.md](scripts-and-operations.md).

| Service | Settings module | Mechanism | Env prefix | `.env` file |
|---|---|---|---|---|
| aiops-sentinel | `services/aiops-sentinel/aiops_sentinel/config.py` | pydantic-settings `BaseSettings` | `SENTINEL_` | `services/aiops-sentinel/.env` (absolute, service-root anchored) |
| person-api | `services/person-api/app/config.py` | pydantic-settings `BaseSettings` | none — field names ARE the env var names | `.env` in the process CWD |
| openwindow | `apps/openwindow/openwindow/config/django_settings.py` | plain `os.getenv` at Django settings import | none | not supported |

Ports are not settings knobs in any of the three: the launch script (`scripts/launch_sentinel_ops.sh`) passes `--host 127.0.0.1 --port 8002/8001` / `runserver 127.0.0.1:8003` on the command line.

## aiops-sentinel

The module's stance, verbatim:

```python
"""Sentinel v2 Settings — D1/D11.

Adopts person-api's `BaseSettings` pattern (fixes v1 sentinel's config
inconsistency: v1 had no Settings at all and read bare `os.environ`).

Every knob carries its design default here; this module is the ONLY place
the model-id string may appear in the repo (D1). The launch script exports
nothing — Settings defaults win; operators override per-knob via
`SENTINEL_*` env vars (e.g. `SENTINEL_QWEN_MODEL=...`).
"""
```

The settings model:

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SENTINEL_", env_file=_SERVICE_ROOT / ".env", extra="ignore"
    )
```

`_SERVICE_ROOT` is `services/aiops-sentinel/`, computed from the module's own location — "CWD-relative paths were a silent-DB-relocation bug — the CLI ('runs from anywhere') and the uvicorn service could open DIFFERENT sqlite files depending on where the process was started" (v9 m15 comment). `get_settings()` is `@lru_cache(maxsize=1)` — "lifespan and CLI share one Settings instance".

### Knobs

Every knob plus its env override (`SENTINEL_` + field name):

| Field | Env var | Default | Design ref | Notes |
|---|---|---|---|---|
| `QWEN_MODEL` | `SENTINEL_QWEN_MODEL` | `Qwen4-35B-A3B-oQ4e-mtp` | D1 | "the only model-id default in the repo. Swap via SENTINEL_QWEN_MODEL, never by editing code" |
| `QWEN_BASE_URL` | `SENTINEL_QWEN_BASE_URL` | `http://127.0.0.1:8000/v1` | — | omlx's OpenAI-compatible surface |
| `QWEN_API_KEY` | `SENTINEL_QWEN_API_KEY` | `1234` | — | "local omlx dummy key — never a real credential" |
| `HOST` | `SENTINEL_HOST` | `127.0.0.1` | M1 | "explicit loopback bind" |
| `PORT` | `SENTINEL_PORT` | `8001` | — | launch script pins 8001 via CLI flag |
| `LLM_TIMEOUT_SECONDS` | `SENTINEL_LLM_TIMEOUT_SECONDS` | `30.0` | D7 | structured-output wrapper budget |
| `LLM_REPAIR_RETRIES` | `SENTINEL_LLM_REPAIR_RETRIES` | `1` | D7 | — |
| `CONFIDENCE_AUTO_THRESHOLD` | `SENTINEL_CONFIDENCE_AUTO_THRESHOLD` | `0.6` | D8 | auto-approve floor; validator below. "certify uses 1.1 to force the approval path" |
| `APPROVAL_TTL_MINUTES` | `SENTINEL_APPROVAL_TTL_MINUTES` | `30` | D4 | "an expired approval can never execute" |
| `APPROVAL_SWEEP_INTERVAL_SECONDS` | `SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS` | `60` | expiry-settlement D3 | `<= 0` disables the periodic task; startup pass still runs |
| `TOOL_TIMEOUT_SECONDS` | `SENTINEL_TOOL_TIMEOUT_SECONDS` | `10.0` | D14 | per-attempt side-effect budget; timeout → UNKNOWN |
| `HTTP_CLIENT_TIMEOUT_SECONDS` | `SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS` | `15.0` | v11 M-1 | must be strictly `>` the tool budget; validator below |
| `EXECUTION_RETENTION_DAYS` | `SENTINEL_EXECUTION_RETENTION_DAYS` | `30` | D9 | approvals/attempts/operations prune window |
| `THREAD_RETENTION_DAYS` | `SENTINEL_THREAD_RETENTION_DAYS` | `7` | D9 | checkpoint-thread prune window |
| `RAG_TOP_K` | `SENTINEL_RAG_TOP_K` | `5` | D5 | retrieval depth |
| `CORRELATION_WINDOW_SECONDS` | `SENTINEL_CORRELATION_WINDOW_SECONDS` | `10` | — | "v1 Correlator concept, now real (dedupe window on ingest)" |
| `STATE_DB_PATH` | `SENTINEL_STATE_DB_PATH` | `<service root>/state/sentinel.sqlite` | D4/D9 | validator below |
| `OPENWINDOW_URL` | `SENTINEL_OPENWINDOW_URL` | `http://127.0.0.1:8003` | — | ingest + incident-status writes |
| `PERSON_API_URL` | `SENTINEL_PERSON_API_URL` | `http://127.0.0.1:8002` | — | telemetry source + remediation POST target |
| `CONTROL_TOKEN` | `SENTINEL_CONTROL_TOKEN` | `None` | v4 D1 | unconfigured → mutators fail closed with 503 |

### The boot-refusing validators

Two invariants refuse boot rather than clamp. The halving floor (`config.py`, verbatim):

```python
    # D8 — auto-approve floor (certify uses 1.1 to force the approval path).
    # v5 D4 (M3): MUST be > 0.5 — the halving invariant. Citation
    # validation halves confidence per failed citation (D5), so ANY halved
    # confidence is <= 0.5; a threshold <= 0.5 could auto-execute a halved
    # RCA, silently defeating the halving safeguard. The validator REFUSES
    # BOOT (raise at config load, error names the invariant) — it never
    # clamps: a silently clamped knob hides misconfiguration, a boot
    # failure names it. certify's 1.1 override is unaffected (> 0.5).
    CONFIDENCE_AUTO_THRESHOLD: float = 0.6

    @field_validator("CONFIDENCE_AUTO_THRESHOLD")
    @classmethod
    def _threshold_above_halving_floor(cls, v: float) -> float:
        if v <= 0.5:
            raise ValueError(...)
        return v
```

The timeout relationship (v11 M-1):

```python
    # v11 M-1 — the httpx client's timeout, explicit (httpx's implicit
    # default is 5s — invisible in this file, enforced somewhere else).
    # Relationship invariant: MUST be strictly > TOOL_TIMEOUT_SECONDS.
    # wait_for(TOOL_TIMEOUT) wraps the client call; if the client timer
    # fires first — or at the same instant — the timeout is misattributed
    # to a transport fault instead of the D14 side-effect budget, and the
    # reconcile wording names the wrong knob. Equality is a race: two
    # timers, one deadline. The validator REFUSES BOOT (raise at config
    # load, message names both values), never clamps — same posture as
    # the D4 halving floor (:62-74).
    HTTP_CLIENT_TIMEOUT_SECONDS: float = 15.0

    @model_validator(mode="after")
    def _client_timeout_above_tool_budget(self) -> "Settings":
        if self.HTTP_CLIENT_TIMEOUT_SECONDS <= self.TOOL_TIMEOUT_SECONDS:
            raise ValueError(...)
        return self
```

The path anchor is the third validator — it rewrites rather than refuses:

```python
    @field_validator("STATE_DB_PATH")
    @classmethod
    def _anchor_state_db_path(cls, v: Path) -> Path:
        """v9 m15: relative values (env overrides — the default is already
        anchored) resolve against the service root; absolute passes through.
        The knob must never depend on the process's CWD."""
        return v if v.is_absolute() else (_SERVICE_ROOT / v)
```

The sweep interval is the deliberate non-validator: `<= 0` disables the periodic task without error — "an operator opt-out, not a boot error: unlike the halving floor, disabling the timer degrades latency, never correctness" (`config.py`).

## person-api

The whole settings module is 29 lines:

```python
import os

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://localhost:5432/person_api"
    MAX_CONCURRENT: int = 10
    SEMAPHORE_TIMEOUT: float = 3.0
    DB_QUERY_TIMEOUT: float = 1.0
    SENTINEL_URL: str | None = None
    # v4 D1 — the shared control-plane secret (same env var name Sentinel
    # reads). Callers present it as `Authorization: Bearer` on the
    # remediation mutator; unconfigured, that route fail-closes with 503
    # (the detail names this env var). The error reporter presents it on
    # analyze posts when configured; the no-op when SENTINEL_URL is unset
    # is unchanged. Read-only surfaces never consult it.
    SENTINEL_CONTROL_TOKEN: str | None = None
    CACHE_TTL: int = 600
    DEFAULT_PAGE_SIZE: int = 20
    MAX_PAGE_SIZE: int = 100

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False)


settings = Settings()
```

| Field | Env var | Default | Notes |
|---|---|---|---|
| `DATABASE_URL` | `DATABASE_URL` | `postgresql+asyncpg://localhost:5432/person_api` | Tests override to `sqlite+aiosqlite:///./test_db.sqlite` |
| `MAX_CONCURRENT` | `MAX_CONCURRENT` | `10` | Semaphore slots; 503 on `SEMAPHORE_TIMEOUT` |
| `SEMAPHORE_TIMEOUT` | `SEMAPHORE_TIMEOUT` | `3.0` | Seconds to wait for a slot |
| `DB_QUERY_TIMEOUT` | `DB_QUERY_TIMEOUT` | `1.0` | `statement_timeout` guard, seconds |
| `SENTINEL_URL` | `SENTINEL_URL` | `None` | Unset = the error reporter is a no-op |
| `SENTINEL_CONTROL_TOKEN` | `SENTINEL_CONTROL_TOKEN` | `None` | Remediation mutator fails closed (503) when unset |
| `CACHE_TTL` | `CACHE_TTL` | `600` | Read-cache TTL, seconds |
| `DEFAULT_PAGE_SIZE` | `DEFAULT_PAGE_SIZE` | `20` | Router default limit |
| `MAX_PAGE_SIZE` | `MAX_PAGE_SIZE` | `100` | Ceiling on `limit` |

No env prefix: the field name IS the env var name, and `case_sensitive=False` makes matching case-insensitive. Unlike sentinel, the `.env` file resolves against the process CWD (`.env`, not an anchored path) — start person-api from `services/person-api/` or the file is missed.

Two more env vars are read outside Settings, in `app/otel.py`:

| Env var | Read as | Effect |
|---|---|---|
| `OTEL_TEST_MODE` / `TESTING` | `== "1"` / `== "true"` | Test mode: disables the real OTLP exporter |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | string, default `localhost:4317` | OTLP gRPC endpoint |

## openwindow

Django settings read env at import time — no pydantic, no `.env` support. The complete list:

| Env var | Setting | Default | Notes |
|---|---|---|---|
| `DJANGO_DEBUG` | `DEBUG` | `false` | Truthy: `1`/`true`/`yes` (case-insensitive) |
| `DJANGO_ALLOWED_HOSTS` | `ALLOWED_HOSTS` | `[]` | Comma-separated |
| `DJANGO_DB_URL` | `DATABASES` | unset → SQLite | `postgres://` URL switches to PostgreSQL (the live integration harness uses it) |
| `DJANGO_DB` | SQLite path | `<openwindow package>/db.sqlite3` | Only consulted when `DJANGO_DB_URL` is unset |
| `SENTINEL_URL` | `SENTINEL_URL` | `http://127.0.0.1:8001` | "every dashboard action ... posts SERVER-SIDE to this base via the proxy views; the browser never talks to Sentinel directly" |
| `SENTINEL_CONTROL_TOKEN` | `SENTINEL_CONTROL_TOKEN` | `None` | Rides as `Bearer` on proxy MUTATOR calls only |
| `SENTINEL_TIMEOUT` | `SENTINEL_TIMEOUT` | `5.0` | Server-side timeout for every Sentinel call the proxies make; "a malformed value fails loudly at settings import" |
| `OPENWINDOW_RAW_LOG_RETENTION_DAYS` | `RAW_LOG_RETENTION_DAYS` | `None` | Opt-in retention window; "Retention destroys evidence, so it is ALWAYS explicit operator intent — no silent default"; malformed values raise at import |

Plus two non-env settings worth knowing:

- `SECRET_KEY` is a hardcoded dev key: `"django-insecure-openwindow-dev-key-change-me"` ("Keep secret key simple for dev/test").
- The CSRF boundary (v4 D3): browser-originated proxy views are CSRF-protected; the three server-to-server routes (ingest, ROI write-back, guarded status) keep `@csrf_exempt` — "a machine caller cannot satisfy a cookie-based CSRF layer".

`DJANGO_SETTINGS_MODULE` is set by `manage.py` (`openwindow.config.django_settings`) and test conftests, not by operators.

## The shared control token: one name, three doors

`SENTINEL_CONTROL_TOKEN` is the one secret that fronts the whole control plane, read three different ways:

| Service | Read mechanism | Field | Behavior when unset |
|---|---|---|---|
| aiops-sentinel | `SENTINEL_` prefix on `CONTROL_TOKEN` | `Settings.CONTROL_TOKEN` | Every mutator answers 503 naming the env var |
| person-api | Field named `SENTINEL_CONTROL_TOKEN` directly | `Settings.SENTINEL_CONTROL_TOKEN` | `/api/v1/remediation/{action}` fail-closes with 503 |
| openwindow | `os.getenv("SENTINEL_CONTROL_TOKEN")` at settings import | module-level constant | Proxy views send no header; Sentinel fail-closes its mutators — "the chain stays closed" |

The posture is identical everywhere: the token rides `Authorization: Bearer` on mutators, read-only surfaces never consult it, and an unconfigured server fails closed loudly (503 naming the env var) rather than answering a silent 401 that "would masquerade as a caller problem" ([hitl-and-execution.md](../concepts/hitl-and-execution.md) quotes `require_control_token` verbatim).

The integration harness generates one per session when unset (`integration/conftest.py`): `os.getenv("SENTINEL_CONTROL_TOKEN") or secrets.token_urlsafe(32)`.

## Env vars outside the services

For completeness — the test/ops surfaces read their own vars (documented in [scripts-and-operations.md](scripts-and-operations.md) and [testing-strategy.md](../testing/testing-strategy.md)):

| Env var | Read by | Purpose |
|---|---|---|
| `CERTIFY_PG_ADDR`, `CERTIFY_LLM_URL` | `scripts/certify.py` | Certify's Postgres address / LLM URL |
| `SLO_LOOKUP_P99_MS`, `SLO_LIST_P99_MS` | `certify.py`, `bench_latency.py` | SLO thresholds (defaults 25 / 150) |
| `PERSON_API_DSN`, `PERSON_API_URL` | `scripts/bench_latency.py` | Benchmark target |
| `CHAOS_LIVE_PERSON_API` | `chaos/test_chaos_harness.py` | Live-harness target (default `http://127.0.0.1:8002`) |
| `MAX_CONCURRENT=10`, `OTEL_TEST_MODE=1`, `DATABASE_URL=sqlite+...` | chaos/person-api test conftests | Test-mode pinning, set before import |

## Where to learn more

| Topic | Doc |
|---|---|
| Launch/kill commands, ports, process management | [scripts-and-operations.md](scripts-and-operations.md) |
| What the control token gates | [hitl-and-execution.md](../concepts/hitl-and-execution.md) |
| Sentinel's boot sequence (preflight, prunes, sweeps) | [aiops-sentinel.md](../services/aiops-sentinel.md) |
| How certify overrides knobs (`SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1`) | [testing-strategy.md](../testing/testing-strategy.md) |
| First-run walkthrough | [getting-started.md](../guide/getting-started.md) |