"""E2E light-poll + retention-command parity on the Postgres engine (v8, live).

The unit suite runs openwindow on SQLite. This leg proves the two query
shapes v8 introduces behave identically on the harness's PostgreSQL-backed
openwindow (v6 precedent: engine-divergence checks live in integration/
against the temp DB):

- the narrowed poll queryset (``.only(light fields)``) serves the light key
  set on Postgres — no ``raw_log`` key, every light key present — and the
  evidence endpoint serves the raw log on demand;
- ``prune_raw_logs`` — the REAL management command through the real
  manage.py against the harness DB (the run_migrations pattern, never an
  in-process import) — NULLs the raw log via the single
  ``.filter(...).update(raw_log=None)`` while the incident itself survives
  fully queryable; idempotent on re-run; inert (exit 0, honest report) with
  no flag and no knob; the knob stands in for the flag when set.

The probe row carries a uuid marker, so it cannot collide with any other
test's guard identity. ``--days 0`` prunes every log-bearing row in the
session DB — harmless here: this file collects after every e2e fault test
(alphabetical order), and the two files after it read no raw log.
"""

import os
import subprocess
import sys
import uuid

import httpx

import conftest as harness


def _run_prune(db_dsn: str, args: list[str], retention_days: str | None) -> subprocess.CompletedProcess:
    """prune_raw_logs through the real manage.py against the harness DB —
    the same subprocess shape the conftest's run_migrations uses. A
    ``retention_days`` of None removes the knob from the child env (the
    unconfigured case); a value sets it."""
    env = os.environ.copy()
    env["DJANGO_DB_URL"] = db_dsn
    env["DJANGO_SETTINGS_MODULE"] = "openwindow.config.django_settings"
    if retention_days is None:
        env.pop("OPENWINDOW_RAW_LOG_RETENTION_DAYS", None)
    else:
        env["OPENWINDOW_RAW_LOG_RETENTION_DAYS"] = retention_days
    return subprocess.run(
        [sys.executable, "manage.py", "prune_raw_logs", *args],
        cwd=str(harness.PROJECT_ROOT / "apps" / "openwindow"),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _assert_ok(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == 0, (
        f"prune_raw_logs must exit 0, got {result.returncode}: "
        f"{result.stdout[-300:]} {result.stderr[-300:]}"
    )
    return result.stdout


async def test_light_poll_and_retention_command_on_postgres(live_stack: dict):
    openwindow = live_stack["openwindow"]
    db_dsn = live_stack["db_dsn"]
    marker = uuid.uuid4().hex[:8]
    probe_rc = f"retention probe {marker}"
    probe_log = f"504 ... retention probe {marker}"

    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        ingest = await ow.post(
            "/api/v1/incidents",
            json={
                "root_cause": probe_rc,
                "confidence": 0.9,
                "target_resource": f"e2e-retention-{marker}",
                "raw_log": probe_log,
            },
        )
        assert ingest.status_code == 201, ingest.text
        incident_id = ingest.json()["id"]

        # --- Poll-trim parity: the narrowed .only(...) queryset on Postgres
        # serves the light key set — the heavy column never rides the wire.
        data = (await ow.get("/dashboard/data/")).json()
        row = next(i for i in data["incidents"] if i["id"] == incident_id)
        for key in (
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
            assert key in row, f"Postgres poll row is missing {key!r}: {row}"
        assert "raw_log" not in row, f"Postgres poll row must not carry raw_log: {row}"

        # --- Evidence endpoint serves the raw log on demand (Postgres read).
        ev = await ow.get(f"/dashboard/incidents/{incident_id}/raw-log/")
        assert ev.status_code == 200, ev.text
        assert ev.json() == {"raw_log": probe_log}

        # --- Knob as the default window: a huge (but datetime-range-safe:
        # ~100 years back) window leaves the fresh probe alone, and the run
        # is NOT inert (the knob was read). NB: absurd windows overflow
        # datetime arithmetic (timezone.now() - timedelta(...) raises
        # OverflowError) — the command takes operator intent as given; a
        # sane huge window is what this leg proves.
        knob_out = _assert_ok(_run_prune(db_dsn, [], retention_days="36500"))
        assert "retention not configured" not in knob_out, knob_out
        assert "pruned raw_log from 0 incident(s)" in knob_out, knob_out

        # --- Inert when unconfigured: no flag, no knob — exit 0, honest
        # report, nothing pruned (spec: retention is inert until configured).
        inert_out = _assert_ok(_run_prune(db_dsn, [], retention_days=None))
        assert "retention not configured" in inert_out, inert_out
        ev = await ow.get(f"/dashboard/incidents/{incident_id}/raw-log/")
        assert ev.json() == {"raw_log": probe_log}, "the inert run must not prune"

        # --- Explicit opt-in: --days 0 prunes the probe's log.
        prune_out = _assert_ok(_run_prune(db_dsn, ["--days", "0"], retention_days=None))
        assert "pruned raw_log from" in prune_out, prune_out

        # --- Idempotent re-run: the second pass finds nothing left to prune.
        again_out = _assert_ok(_run_prune(db_dsn, ["--days", "0"], retention_days=None))
        assert "pruned raw_log from 0 incident(s)" in again_out, again_out

        # --- The incident survives; only the raw log expired. The evidence
        # endpoint answers the honest empty state, and the poll row remains
        # fully queryable (Postgres .filter(...).update() parity).
        ev = await ow.get(f"/dashboard/incidents/{incident_id}/raw-log/")
        assert ev.status_code == 200, ev.text
        assert ev.json() == {"raw_log": None}
        data = (await ow.get("/dashboard/data/")).json()
        row = next(i for i in data["incidents"] if i["id"] == incident_id)
        assert row["root_cause"] == probe_rc
        assert row["status"] == "NEW"
        assert "raw_log" not in row