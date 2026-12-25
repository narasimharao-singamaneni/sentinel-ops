"""v4 Task 2.1 — the control-plane token gate on person-api's mutator.

The spec delta's scenarios against ``POST /api/v1/remediation/{action}``:

- unconfigured server -> **503**, detail NAMES ``SENTINEL_CONTROL_TOKEN``,
  counters never move (fail closed AND visible);
- missing / mismatched / malformed credential -> **401**, counters never
  move (zero side effect — the mutation never runs);
- valid credential -> **200**, the action behaves exactly as before;
- the read surface (health, telemetry, the counters they carry additively)
  never consults the token — configured, unconfigured, wrong credential,
  all unchanged.

Harness: conftest's ``client`` (presents nothing; token unconfigured by
default — the fail-closed posture) and ``control_client`` (configured +
Bearer header riding every request). Zero mocks; real ASGI app.
"""

from __future__ import annotations

import httpx
import pytest

from app.config import settings
from app.remediation import _counters

# Any value works for the matrix tests — the gate only compares what the
# server has configured against what the caller presents. (The valid-token
# tests ride ``control_client``, whose token is conftest-internal.)
MATRIX_TOKEN = "matrix-control-token"


# ---------------------------------------------------------------------------
# 503 — unconfigured server fails closed, naming the env var
# ---------------------------------------------------------------------------


async def test_unconfigured_server_answers_503_naming_env_var(client: httpx.AsyncClient):
    assert settings.SENTINEL_CONTROL_TOKEN is None  # the fail-closed default
    resp = await client.post("/api/v1/remediation/flush_cache")
    assert resp.status_code == 503
    assert "SENTINEL_CONTROL_TOKEN" in resp.json()["detail"]


async def test_unconfigured_server_503_has_zero_side_effect(client: httpx.AsyncClient):
    flush_before = _counters["flush_count"]
    reset_before = _counters["reset_count"]
    resp = await client.post("/api/v1/remediation/reset_pool")
    assert resp.status_code == 503
    assert _counters["flush_count"] == flush_before
    assert _counters["reset_count"] == reset_before


# ---------------------------------------------------------------------------
# 401 — missing / mismatched / malformed credentials
# ---------------------------------------------------------------------------


async def test_missing_credential_answers_401(client: httpx.AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "SENTINEL_CONTROL_TOKEN", MATRIX_TOKEN)
    flush_before = _counters["flush_count"]
    resp = await client.post("/api/v1/remediation/flush_cache")  # no header
    assert resp.status_code == 401
    assert _counters["flush_count"] == flush_before  # zero side effect


async def test_mismatched_credential_answers_401(client: httpx.AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "SENTINEL_CONTROL_TOKEN", MATRIX_TOKEN)
    resp = await client.post(
        "/api/v1/remediation/flush_cache",
        headers={"Authorization": "Bearer not-the-token"},
    )
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        MATRIX_TOKEN,  # no scheme at all
        f"Token {MATRIX_TOKEN}",  # wrong scheme
        "Bearer",  # scheme, no credential
        f"bearer {MATRIX_TOKEN[:-1]}",  # case-insensitive scheme, wrong token
    ],
)
async def test_malformed_credential_answers_401(
    client: httpx.AsyncClient, monkeypatch, header: str
):
    monkeypatch.setattr(settings, "SENTINEL_CONTROL_TOKEN", MATRIX_TOKEN)
    resp = await client.post(
        "/api/v1/remediation/reset_pool", headers={"Authorization": header}
    )
    assert resp.status_code == 401


async def test_gate_runs_before_whitelist_check(client: httpx.AsyncClient, monkeypatch):
    """An unauthenticated caller gets 401 even for an unknown action — the
    gate sits in front of the whitelist, so the whitelist is never leaked
    to an unauthenticated caller (a 404 would confirm the path exists)."""
    monkeypatch.setattr(settings, "SENTINEL_CONTROL_TOKEN", MATRIX_TOKEN)
    resp = await client.post("/api/v1/remediation/not-a-real-action")
    assert resp.status_code == 401  # NOT 404


# ---------------------------------------------------------------------------
# 200 — the valid credential opens the mutator
# ---------------------------------------------------------------------------


async def test_valid_token_proceeds_exactly_as_before(control_client: httpx.AsyncClient):
    """The unchanged-behavior scenario: valid token -> the whitelisted
    action runs, counters bump, body shape untouched."""
    before = _counters["flush_count"]
    resp = await control_client.post("/api/v1/remediation/flush_cache")
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "flush_cache"
    assert body["applied_at"].endswith("Z")
    assert body["flush_count"] == _counters["flush_count"] == before + 1


async def test_lowercase_bearer_scheme_accepted(control_client: httpx.AsyncClient):
    """Scheme matching is case-insensitive (same posture as Sentinel's).
    The presented token is whatever ``control_client`` configured."""
    resp = await control_client.post(
        "/api/v1/remediation/flush_cache",
        headers={"Authorization": f"bearer {settings.SENTINEL_CONTROL_TOKEN}"},
    )
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Read-only surface is unaffected — GETs never consult the token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "/health",
        "/api/v1/telemetry/cache",  # carries flush_count (the counters surface)
        "/api/v1/telemetry/pool",  # carries reset_count
    ],
)
async def test_read_surface_open_when_unconfigured(client: httpx.AsyncClient, url: str):
    assert settings.SENTINEL_CONTROL_TOKEN is None
    resp = await client.get(url)
    assert resp.status_code == 200, url


async def test_read_surface_open_with_wrong_credential(
    client: httpx.AsyncClient, monkeypatch
):
    """A WRONG credential on a GET changes nothing — GETs never consult
    the token (not even to reject)."""
    monkeypatch.setattr(settings, "SENTINEL_CONTROL_TOKEN", MATRIX_TOKEN)
    resp = await client.get(
        "/api/v1/telemetry/cache", headers={"Authorization": "Bearer nope"}
    )
    assert resp.status_code == 200