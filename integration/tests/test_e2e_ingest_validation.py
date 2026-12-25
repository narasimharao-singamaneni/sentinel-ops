"""E2E ingest validation + long root_cause on the Postgres engine (v6, live).

The unit suite runs openwindow on SQLite, which does NOT enforce varchar
limits — an over-length insert would silently succeed there. On Postgres the
schema limit raises an unhandled truncation error at INSERT (a 500) unless
the view validates lengths first. These tests POST directly to openwindow's
ingest endpoint (the S2S route the Sentinel reporter uses — csrf-exempt,
untokened) against the harness's Postgres-backed openwindow, proving the
4xx-before-write contract on the engine where the divergence would bite.

Covered (sentinel-ops-v6 tasks 3.1 / 3.2):

- over-length ``target_resource`` (256 chars vs the model's 255) and
  over-length ``policy_mode`` (21 vs 20) -> 400 naming the field, never a
  500, and no row written;
- a valid payload is unchanged (201, ``duplicate`` false);
- a long (~7 KB) ``root_cause`` ingests cleanly on Postgres — with the old
  (root_cause, target_resource) btree index dropped (v6 D5), the ~2,704-byte
  index value limit can no longer be hit — and the dedup guard still
  resolves the match by equality over the target+window-narrowed rows
  (absorption carries ``duplicate`` true and the existing id, never a
  phantom lifecycle status).

Covered (sentinel-ops-v10 M1):

- non-string ``policy_mode`` (number, list, object) -> 400 naming the
  field, never a 500 — on Postgres the unconverted value would otherwise
  raise at the varchar write;
- non-finite floats in ``roi``/``citations`` — ``NaN``/``Infinity``
  literals and the ``1e400`` overflow (which Python's parser turns into
  ``inf``, invisible to any literal-based check) -> 400 naming the field,
  never a 500 — the jsonb write raises on every engine otherwise.

Identity is unique per run (uuid markers) so these rows cannot collide with
any other test's guard identity, in either direction.
"""

import json
import uuid

import httpx


async def test_overlength_target_resource_returns_400(live_stack: dict):
    openwindow = live_stack["openwindow"]
    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        resp = await ow.post(
            "/api/v1/incidents",
            json={
                "root_cause": f"validation probe {uuid.uuid4().hex}",
                "confidence": 0.9,
                "target_resource": "t" * 256,  # one over the model's 255
            },
        )
        assert resp.status_code == 400, f"over-length target_resource must be a 400, never a 500: {resp.status_code} {resp.text[:200]}"
        assert "target_resource" in resp.json()["detail"]

        # No row written: the dashboard still holds no incident with that target.
        data = (await ow.get("/dashboard/data/")).json()
        assert not any(i.get("target_resource") == "t" * 256 for i in data["incidents"])


async def test_overlength_policy_mode_returns_400(live_stack: dict):
    openwindow = live_stack["openwindow"]
    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        resp = await ow.post(
            "/api/v1/incidents",
            json={
                "root_cause": f"validation probe {uuid.uuid4().hex}",
                "confidence": 0.9,
                "target_resource": f"e2e-ingest-{uuid.uuid4().hex[:8]}",
                "policy_mode": "m" * 21,  # one over the model's 20
            },
        )
        assert resp.status_code == 400, f"over-length policy_mode must be a 400, never a 500: {resp.status_code} {resp.text[:200]}"
        assert "policy_mode" in resp.json()["detail"]


async def test_non_string_policy_mode_returns_400(live_stack: dict):
    """v10 M1: a non-string policy_mode must be a 400 naming the field —
    on Postgres the unconverted value would otherwise raise at the varchar
    write (a 500) past the isinstance-guarded length check."""
    openwindow = live_stack["openwindow"]
    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        targets = []
        for bad in (42, ["auto"], {"mode": "auto"}):
            target = f"e2e-ingest-{uuid.uuid4().hex[:8]}"
            targets.append(target)
            resp = await ow.post(
                "/api/v1/incidents",
                json={
                    "root_cause": f"validation probe {uuid.uuid4().hex}",
                    "confidence": 0.9,
                    "target_resource": target,
                    "policy_mode": bad,
                },
            )
            assert resp.status_code == 400, f"non-str policy_mode must be a 400, never a 500: {resp.status_code} {resp.text[:200]}"
            assert "policy_mode" in resp.json()["detail"]

        # No row written: the dashboard holds none of the probes' targets.
        data = (await ow.get("/dashboard/data/")).json()
        present = {i.get("target_resource") for i in data["incidents"]}
        assert not (set(targets) & present)


async def test_non_finite_floats_return_400(live_stack: dict):
    """v10 M1: NaN/Infinity literals and the 1e400 overflow must be 400s
    naming the field — the jsonb write raises on Postgres otherwise. The
    bodies are raw text so the 1e400 literal survives to the view's parser
    (json.dumps would render inf as ``Infinity``, hiding the overflow path).
    """
    openwindow = live_stack["openwindow"]

    def body(**extra: object) -> str:
        payload = {
            "root_cause": f"validation probe {uuid.uuid4().hex}",
            "confidence": 0.9,
            "target_resource": f"e2e-ingest-{uuid.uuid4().hex[:8]}",
        }
        payload.update(extra)
        return json.dumps(payload)

    cases = [
        # (field the 400 must name, raw JSON fragment spliced into the body)
        ("roi", ', "roi": {"manual_estimate_minutes": NaN}'),
        ("roi", ', "roi": {"manual_estimate_minutes": Infinity}'),
        ("roi", ', "roi": {"manual_estimate_minutes": 1e400}'),
        ("citations", ', "citations": [{"trace_id": "t", "score": NaN}]'),
        ("citations", ', "citations": [{"trace_id": "t", "score": 1e400}]'),
    ]
    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        for field, fragment in cases:
            raw = body()
            raw = raw[: raw.rfind("}")] + f"{fragment}}}"
            resp = await ow.post(
                "/api/v1/incidents",
                content=raw,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status_code == 400, (
                f"non-finite {field} ({fragment}) must be a 400, never a 500: "
                f"{resp.status_code} {resp.text[:200]}"
            )
            assert field in resp.json()["detail"]


async def test_valid_payload_unchanged_and_long_root_cause_dedups(live_stack: dict):
    openwindow = live_stack["openwindow"]
    marker = uuid.uuid4().hex
    long_rc = f"database query timeout on pg_sleep ({marker}) — " * 200  # ~9 KB
    payload = {
        "root_cause": long_rc,
        "confidence": 0.9,
        "target_resource": f"e2e-longrc-{marker[:8]}",
    }
    async with httpx.AsyncClient(base_url=openwindow, timeout=10.0) as ow:
        first = await ow.post("/api/v1/incidents", json=payload)
        assert first.status_code == 201, (
            f"a long root_cause must ingest cleanly on Postgres (no index failure): "
            f"{first.status_code} {first.text[:200]}"
        )
        body1 = first.json()
        assert body1["duplicate"] is False
        assert body1["status"] == "NEW"

        second = await ow.post("/api/v1/incidents", json=payload)
        assert second.status_code == 201, second.text
        body2 = second.json()
        # Absorption: the existing incident's identifiers, duplicate true —
        # and NEVER a phantom lifecycle status (v6 D2).
        assert body2["duplicate"] is True
        assert body2["id"] == body1["id"]
        assert "status" not in body2