"""Sentinel v2 Settings — D1/D11.

Adopts person-api's `BaseSettings` pattern (fixes v1 sentinel's config
inconsistency: v1 had no Settings at all and read bare `os.environ`).

Every knob carries its design default here; this module is the ONLY place
the model-id string may appear in the repo (D1). The launch script exports
nothing — Settings defaults win; operators override per-knob via
`SENTINEL_*` env vars (e.g. `SENTINEL_QWEN_MODEL=...`).
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# v9 m15: CWD-relative paths were a silent-DB-relocation bug — the CLI
# ("runs from anywhere", rag/index.py) and the uvicorn service could open
# DIFFERENT sqlite files depending on where the process was started. Every
# path default anchors to the SERVICE ROOT (services/aiops-sentinel/); a
# RELATIVE SENTINEL_STATE_DB_PATH override resolves against it too, so CWD
# never picks the state file. Absolute values (tests, operators) pass
# through untouched.
_SERVICE_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SENTINEL_", env_file=_SERVICE_ROOT / ".env", extra="ignore"
    )

    # D1 — the only model-id default in the repo. omlx serves one model at a
    # time; this is the v2 target. Swap via SENTINEL_QWEN_MODEL, never by
    # editing code.
    QWEN_MODEL: str = "Qwen4-35B-A3B-oQ4e-mtp"
    QWEN_BASE_URL: str = "http://127.0.0.1:8000/v1"
    QWEN_API_KEY: str = Field(
        default="1234",
        description=(
            "local omlx dummy key — never a real credential; real "
            "deployments source SENTINEL_QWEN_API_KEY from env"
        ),
    )

    # M1 — explicit loopback bind (design D11).
    HOST: str = "127.0.0.1"
    PORT: int = 8001

    # D7 — structured-output wrapper budget.
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_REPAIR_RETRIES: int = 1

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
            raise ValueError(
                f"CONFIDENCE_AUTO_THRESHOLD must be > 0.5 (got {v!r}) — "
                "the halving invariant: failed citation validation halves "
                "confidence, so any halved confidence is <= 0.5; a "
                "threshold <= 0.5 could auto-execute a halved RCA"
            )
        return v
    # D4 — approval rows expire; an expired approval can never execute.
    APPROVAL_TTL_MINUTES: int = 30

    # approval-expiry-settlement D3 — the approval sweep's period. Startup
    # pass runs REGARDLESS (restart recovery is instant, not timer-bound);
    # this knob only bounds how long a newly expired row waits for its
    # settle-and-resume while the process lives. <= 0 disables the periodic
    # task (startup still sweeps) — an operator opt-out, not a boot error:
    # unlike the halving floor, disabling the timer degrades latency, never
    # correctness (rows still settle on the next restart or a late claim's
    # follow-up read).
    APPROVAL_SWEEP_INTERVAL_SECONDS: int = 60

    # D14 — per-attempt side-effect budget; timeout -> UNKNOWN, never a
    # blind retry.
    TOOL_TIMEOUT_SECONDS: float = 10.0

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
            raise ValueError(
                f"HTTP_CLIENT_TIMEOUT_SECONDS ({self.HTTP_CLIENT_TIMEOUT_SECONDS!r}) "
                f"must be strictly > TOOL_TIMEOUT_SECONDS "
                f"({self.TOOL_TIMEOUT_SECONDS!r}) — the D14 side-effect "
                "budget must fire before the client timer, or timeouts are "
                "misattributed to a transport fault instead of the budget"
            )
        return self

    # D9 — startup retention sweeps.
    EXECUTION_RETENTION_DAYS: int = 30
    THREAD_RETENTION_DAYS: int = 7

    # D5 — runbook retrieval.
    RAG_TOP_K: int = 5

    # v1 Correlator concept, now real (dedupe window on ingest).
    CORRELATION_WINDOW_SECONDS: int = 10

    # D4/D9 — one SQLite file for app state + LangGraph checkpoints.
    # Default anchors to the service root (v9 m15 — never CWD-dependent);
    # a relative override resolves against the service root too.
    STATE_DB_PATH: Path = _SERVICE_ROOT / "state" / "sentinel.sqlite"

    @field_validator("STATE_DB_PATH")
    @classmethod
    def _anchor_state_db_path(cls, v: Path) -> Path:
        """v9 m15: relative values (env overrides — the default is already
        anchored) resolve against the service root; absolute passes through.
        The knob must never depend on the process's CWD."""
        return v if v.is_absolute() else (_SERVICE_ROOT / v)

    # Service URLs (same-machine stack; loopback only).
    OPENWINDOW_URL: str = "http://127.0.0.1:8003"
    # Telemetry source for get_service_telemetry.
    PERSON_API_URL: str = "http://127.0.0.1:8002"

    # v4 D1 — the shared control-plane secret (env SENTINEL_CONTROL_TOKEN
    # via the prefix). Callers present it as `Authorization: Bearer` on
    # every mutator; unconfigured, the mutators fail closed with 503 (the
    # detail names this env var — a misconfiguration must be visible, never
    # a silent 401 that looks like a caller problem). Read-only GETs never
    # consult it.
    CONTROL_TOKEN: str | None = None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached factory — lifespan and CLI share one Settings instance."""
    return Settings()
