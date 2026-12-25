"""+v: the live harness brings up all three services healthy on a fresh temp openwindow DB."""

import asyncpg
import httpx

import conftest as harness
import e2e_helpers


async def test_all_three_services_ready(live_stack: dict):
    async with httpx.AsyncClient(timeout=5.0) as client:
        person_api = await client.get(f"{live_stack['person_api']}/health")
        sentinel = await client.get(f"{live_stack['sentinel']}/health")
        openwindow = await client.get(f"{live_stack['openwindow']}/health/")

    assert person_api.status_code == 200, f"person-api health: {person_api.text}"
    assert sentinel.status_code == 200, f"sentinel health: {sentinel.text}"
    assert openwindow.status_code == 200, f"openwindow health: {openwindow.text}"
    assert person_api.json().get("status") == "healthy"
    assert openwindow.json().get("status") == "healthy"


async def test_temp_db_created_and_migrated(live_stack: dict):
    db_name = live_stack["db_name"]
    assert db_name.startswith("openwindow_test_")

    conn = await asyncpg.connect(harness.admin_dsn(), timeout=5.0)
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db_name)
        assert exists == 1, f"temp database {db_name} missing before tests ran"
    finally:
        await conn.close()

    db_conn = await asyncpg.connect(live_stack["db_dsn"], timeout=5.0)
    try:
        migrations = await db_conn.fetchval("SELECT count(*) FROM django_migrations")
        assert migrations >= 3, f"expected >=3 applied migrations, found {migrations}"
        table = await db_conn.fetchval(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'incidents_incident'"
        )
        assert table == 1, "incidents_incident table missing after migrations"
    finally:
        await db_conn.close()


async def test_dashboard_data_endpoint_on_fresh_temp_db(live_stack: dict):
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(f"{live_stack['openwindow']}/dashboard/data/")

    assert response.status_code == 200
    data = response.json()
    # v6 (M4): total / new / executed / duplicate (the DuplicateHit ledger) —
    # the approved chip key is gone (nothing writes APPROVED).
    for key in ("total", "new", "executed", "duplicate"):
        assert isinstance(data["counts"][key], int), f"counts.{key} missing or non-int: {data['counts']}"
    assert "approved" not in data["counts"], f"the dead approved chip must be gone: {data['counts']}"
    assert isinstance(data["totals"]["time_saved_minutes"], (int, float))
    assert isinstance(data["incidents"], list)
    if data["counts"]["total"] == 0:
        assert data["totals"]["time_saved_minutes"] == 0
        assert data["incidents"] == []


async def test_untokened_mutator_is_refused_401(live_stack: dict):
    """v4 D1/D2 — the control-plane gate is live on the harness stack: a
    mutator POST with no Bearer credential is refused 401 BEFORE the body is
    parsed (zero ingestion, the graph never invoked), read-only GETs never
    consult the token, and the configured credential itself reaches body
    validation. The tokened probe sends MALFORMED JSON on purpose: the decode
    error 422s at parsing — proof the gate passed the credential without
    running a single graph invocation or writing a row."""
    async with httpx.AsyncClient(base_url=live_stack["sentinel"], timeout=10.0) as anon:
        resp = await anon.post("/api/v1/analyze", content=b"not json")
        assert resp.status_code == 401, f"untokened analyze must be refused 401: {resp.status_code}"
        # Read-only routes never consult the token — untokened, they still answer.
        assert (await anon.get("/api/v1/approvals")).status_code == 200

    async with httpx.AsyncClient(
        base_url=live_stack["sentinel"],
        timeout=10.0,
        headers=e2e_helpers.control_auth_headers(live_stack["control_token"]),
    ) as authed:
        resp = await authed.post("/api/v1/analyze", content=b"not json")
        assert resp.status_code == 422, (
            f"tokened analyze must pass the gate and fail body parsing (422): {resp.status_code}"
        )
