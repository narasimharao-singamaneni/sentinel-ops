"""v5 D4 (M3) — the CONFIDENCE_AUTO_THRESHOLD validator.

The halving invariant: citation validation halves confidence per failed
citation (D5), so any halved confidence is <= 0.5. A threshold <= 0.5
could auto-execute a halved RCA — the validator REFUSES BOOT (raises at
config load, message names the invariant), it never clamps: a silently
clamped knob hides misconfiguration, a boot failure names it.

Verified via direct ``Settings(CONFIDENCE_AUTO_THRESHOLD=...)`` — init
kwargs match field names regardless of the ``SENTINEL_`` env prefix — and
via the env-var path (what "refuses boot" means in production: the launch
script exports nothing, operators override per-knob via env). certify's
1.1 override (> 0.5) is unaffected — pinned here too.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aiops_sentinel.config import Settings


@pytest.mark.parametrize("bad", [0.4, 0.5])
def test_threshold_at_or_below_halving_floor_refuses_boot(bad: float) -> None:
    # The message names the invariant (design D4: "an error message naming
    # the invariant"), not just the bound.
    with pytest.raises(ValidationError) as excinfo:
        Settings(CONFIDENCE_AUTO_THRESHOLD=bad)
    assert "halving invariant" in str(excinfo.value)
    assert str(bad) in str(excinfo.value) or repr(bad) in str(excinfo.value)


@pytest.mark.parametrize("good", [0.6, 1.1])
def test_threshold_above_the_floor_boots(good: float) -> None:
    # 0.6 = the shipped default; 1.1 = certify's approval-forcing override
    # (unaffected by the validator).
    settings = Settings(CONFIDENCE_AUTO_THRESHOLD=good)
    assert settings.CONFIDENCE_AUTO_THRESHOLD == good


def test_default_boots() -> None:
    assert Settings().CONFIDENCE_AUTO_THRESHOLD == 0.6


def test_env_var_path_refuses_boot_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # The production load path: SENTINEL_CONFIDENCE_AUTO_THRESHOLD in the
    # environment — same refusal, same message.
    monkeypatch.setenv("SENTINEL_CONFIDENCE_AUTO_THRESHOLD", "0.4")
    with pytest.raises(ValidationError, match="halving invariant"):
        Settings()


# ---------------------------------------------------------------------------
# v11 M-1 — HTTP_CLIENT_TIMEOUT_SECONDS must sit strictly above the tool budget
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_t", [10.0, 5.0])
def test_client_timeout_at_or_below_tool_budget_refuses_boot(
    client_t: float,
) -> None:
    # v11 M-1: equality is a race (two timers, one deadline); below is
    # misattribution. The message names BOTH knobs and values.
    with pytest.raises(ValidationError) as exc_info:
        Settings(HTTP_CLIENT_TIMEOUT_SECONDS=client_t)  # budget default 10.0
    msg = str(exc_info.value)
    assert "HTTP_CLIENT_TIMEOUT_SECONDS" in msg
    assert "TOOL_TIMEOUT_SECONDS" in msg


def test_client_timeout_relationship_defaults_and_test_shape_pass() -> None:
    # prod default (15.0 > 10.0) and the suite's shape (0.7 > 0.5).
    assert Settings().HTTP_CLIENT_TIMEOUT_SECONDS == 15.0
    Settings(TOOL_TIMEOUT_SECONDS=0.5, HTTP_CLIENT_TIMEOUT_SECONDS=0.7)


def test_client_timeout_env_path_refuses_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    # The env-var path — how an operator actually misconfigures this.
    monkeypatch.setenv("SENTINEL_HTTP_CLIENT_TIMEOUT_SECONDS", "5.0")
    with pytest.raises(ValidationError):
        Settings()


# ---------------------------------------------------------------------------
# v9 m15 — path anchoring: CWD never picks the state file
# ---------------------------------------------------------------------------


def test_state_db_path_default_is_service_root_anchored() -> None:
    """The default anchors to the SERVICE ROOT — the CLI ("runs from
    anywhere") and the uvicorn service open the SAME sqlite file no matter
    where the process started. The CWD-relative default silently relocated
    the dev DB when the CLI ran elsewhere."""
    from aiops_sentinel.config import _SERVICE_ROOT

    default = Settings().STATE_DB_PATH
    assert default == _SERVICE_ROOT / "state" / "sentinel.sqlite"
    assert default.is_absolute()


def test_relative_env_override_anchors_to_service_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A RELATIVE SENTINEL_STATE_DB_PATH resolves against the service root —
    still CWD-independent. Absolute overrides pass through untouched."""
    from aiops_sentinel.config import _SERVICE_ROOT

    monkeypatch.chdir(tmp_path)  # CWD must not matter
    monkeypatch.setenv("SENTINEL_STATE_DB_PATH", "state/other.sqlite")
    assert Settings().STATE_DB_PATH == _SERVICE_ROOT / "state" / "other.sqlite"

    monkeypatch.setenv("SENTINEL_STATE_DB_PATH", str(tmp_path / "abs.sqlite"))
    assert Settings().STATE_DB_PATH == tmp_path / "abs.sqlite"


# ---------------------------------------------------------------------------
# approval-expiry-settlement D3 — the sweep interval knob
# ---------------------------------------------------------------------------


def test_sweep_interval_default_and_disable_semantics() -> None:
    """Default 60s (TTL is 30 minutes — 60s granularity is ample). <= 0 is
    a VALID value that disables the periodic task (startup still runs):
    the knob is an operator opt-out, never a boot error — disabling the
    timer degrades settle latency, never correctness."""
    assert Settings().APPROVAL_SWEEP_INTERVAL_SECONDS == 60
    for disabled in (0, -1):
        assert Settings(APPROVAL_SWEEP_INTERVAL_SECONDS=disabled).APPROVAL_SWEEP_INTERVAL_SECONDS == disabled


def test_sweep_interval_env_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # The production override path — SENTINEL_ prefix, per-knob.
    monkeypatch.setenv("SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS", "5")
    assert Settings().APPROVAL_SWEEP_INTERVAL_SECONDS == 5