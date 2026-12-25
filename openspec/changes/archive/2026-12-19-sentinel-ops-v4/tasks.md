# Tasks

## 1. Sentinel token (mutators fail closed)

- [x] 1.1 Add `CONTROL_TOKEN: str | None = None` to `aiops_sentinel/config.py` (env `SENTINEL_CONTROL_TOKEN` via the existing prefix); build one auth dependency for mutator routes — `POST /api/v1/analyze`, the approval decision + acknowledge routes, operation reconcile/retry — returning 503 (server unconfigured, detail names the missing env var) or 401 (missing/mismatched `Authorization: Bearer`, compared with `hmac.compare_digest`); GET routes untouched; verify: Sentinel unit tests cover 503/401/200 per mutator and confirm GETs need no token (uv run pytest from services/aiops-sentinel)

## 2. person-api token (remediation + reporter)

- [x] 2.1 Read `SENTINEL_CONTROL_TOKEN` in person-api settings (cross-service precedent: `SENTINEL_URL`); gate `POST /api/v1/remediation/{action}` with the same 503/401 semantics (constant-time token comparison, `hmac.compare_digest`; `GET /api/v1/remediation/counters` and telemetry stay open); make the error reporter present the token on analyze posts when configured (unconfigured Sentinel URL remains a complete no-op); verify: person-api tests cover the gated POST and the reporter header (uv run pytest from services/person-api)

## 3. openwindow CSRF + identifier validation

- [x] 3.1 Add `MIDDLEWARE` with `CsrfViewMiddleware` to `config/django_settings.py`; remove `@csrf_exempt` from `dashboard_execute_decision`, `dashboard_acknowledge`, `dashboard_reconcile`, `dashboard_retry`; KEEP it on `ingest_incident`, `update_incident_roi`, `update_incident_status`; dashboard JS attaches `X-CSRFToken` from the cookie on mutating fetches; verify: openwindow tests — proxy POST without CSRF token → 403, with cookie+header → passes, server-to-server POSTs unchanged (uv run pytest from apps/openwindow)
- [x] 3.2 Validate interpolated identifiers in the proxy views before URL building: `operation_id` against `^op-[0-9a-f]{32}$` (the `_new_id` shape); `thread_id` against `^incident-[0-9a-f]{16}-[0-9a-f]{8}$` (the verified `_thread_id_for` output — `api.py:657-662`: sha256 of the fingerprint + uuid4 suffix, uniform across fingerprint shapes); action segments against the policy whitelist; malformed → 400 naming the field with zero outbound calls; verify: injection tests (e.g. `operation_id` = `../../evil`) assert 400 and an outbound-call spy stays at zero

## 4. Provisioning wiring

- [x] 4.1 `scripts/launch_sentinel_ops.sh`: generate a per-launch random token (e.g. `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`) unless `SENTINEL_CONTROL_TOKEN` is already set in the environment; export it to all three child processes; never echo the token to logs; verify: launched stack passes the live harness's auth checks and a bare `curl` mutator call without the header gets 401
- [x] 4.2 Integration harness + `scripts/certify.py`: set `SENTINEL_CONTROL_TOKEN` for all started services (session-scoped random value); add the real CSRF handshake (fetch dashboard page → `csrftoken` cookie → `X-CSRFToken` header) to every test-driven proxy POST (approve-to-execution loop, graph-level loop, certify HITL proof); verify: the live suite and certify run green against a tokened stack

## 5. Integration

- [x] 5.1 Full battery: `uv run python scripts/run_all_tests.py` green (all suites, exit 0); manual walkthrough: browser approve/reject/acknowledge/reconcile/retry work, `curl` mutators without token → 401, stack boots from a clean shell via the launcher; walkthrough recorded in this change's log.md
- [x] 5.2 Update the `USER_GUIDE.md` mutator examples to carry the token: the scenario-C direct-decision `curl -X POST :8001/api/v1/execute` (around line 170) gains `-H "Authorization: Bearer $SENTINEL_CONTROL_TOKEN"` and a one-line note on where the operator reads the token (launcher-generated, printed nowhere — check the launching shell or re-set it explicitly); the read-only curls (`/health`, `/dashboard/data/`, `/api/v1/approvals` GET) stay untouched. No other guide example breaks: the person-api reporter and dashboard JS pick the token up automatically

## Workflow follow-up

- Commits are user-owned: the operator commits this change after implementation and the full battery are green (the agent never runs `git commit`/`git push`). Archive `sentinel-ops-v4` only on explicit operator instruction — and after `sentinel-ops-v3` is archived, since v4's harness delta stacks on the main spec.