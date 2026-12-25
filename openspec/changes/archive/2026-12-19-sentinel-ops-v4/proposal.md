# Proposal

Part of the v2+v3 code-review remediation series (C1 + M1–M9). This change carries **C1** — the Critical finding. The 33 Minors are triaged into a follow-up; carried flags not selected by the operator stay unresolved. Commits are user-owned: the operator commits after implementation and testing; the agent never runs `git commit`/`git push`.

## Why

The control plane has no trust boundary. Sentinel's mutating endpoints — `POST /api/v1/analyze` (which executes inline on the AUTO path), the approval decision/acknowledge routes, and the operation reconcile/retry routes — are unauthenticated, as is person-api's `POST /api/v1/remediation/{action}` (`services/person-api/app/remediation.py:54`, wide open on :8002): any process that can reach ports 8001/8002/8003 can flush caches, reset connection pools, and record approval decisions with no caller identity (finding C1). Two openwindow aggravators ride the same finding: the dashboard proxy views interpolate caller-supplied `operation_id`/action strings into outbound Sentinel URLs via f-string (`views.py:612`) with only a non-empty check (`_operation_action`, `views.py:596-602`) — a path-injection surface; and openwindow configures no `MIDDLEWARE` at all — every POST view carries a blanket `@csrf_exempt`, so a malicious page in the operator's browser can POST to the loopback dashboard's mutating endpoints (CSRF against a loopback service is a real, documented attack class).

## What Changes

- Introduce one shared control-plane secret, env var `SENTINEL_CONTROL_TOKEN`, required on every mutating endpoint across the three services via `Authorization: Bearer <token>`: Sentinel mutators (analyze, approvals execute/acknowledge, operations reconcile/retry), person-api `POST /api/v1/remediation/{action}`, and the token Sentinel's execution handlers present to person-api. Missing/invalid caller token → 401; server-side token unconfigured → 503 (fail-closed, visible misconfiguration). Read-only GETs (health, listings, counters, telemetry) are unchanged.
- openwindow enables `CsrfViewMiddleware` (new `MIDDLEWARE` in `config/django_settings.py`); the four browser-originated proxy views (`dashboard_execute_decision`, `dashboard_acknowledge`, `dashboard_reconcile`, `dashboard_retry`) lose their `@csrf_exempt`; the three server-to-server routes (`ingest_incident`, `update_incident_roi`, `update_incident_status`) keep it. Dashboard JS attaches `X-CSRFToken` from the CSRF cookie.
- Proxy views validate interpolated identifiers against strict patterns before building outbound URLs (`operation_id` must match `^op-[0-9a-f]{32}$`, the `_new_id` generator's shape; `thread_id`/action segments matched to their generators' formats) — malformed input → 400 with zero outbound calls.
- Provisioning: `scripts/launch_sentinel_ops.sh` generates a per-launch random token and exports it to all three child processes; the integration harness and `scripts/certify.py` wire a session token; person-api's error reporter, openwindow's proxy views, and Sentinel's handlers present it. The harness's approval flow additionally performs a real CSRF handshake (fetch the page, take the `csrftoken` cookie, send the header) — no mocks.
- The MCP mount is unchanged — it already carries the localhost-only 421 guard; tokenizing it is deferred with a trigger condition (design D5). No user accounts: operator identity stays self-declared (design D5).

## Capabilities

### New Capabilities

- `control-plane-auth`: the shared-secret trust boundary across the three-service control plane — which endpoints are mutating and require the token, how browser POSTs are CSRF-protected while server-to-server routes stay exempt, how identifiers are validated before outbound URL interpolation, and how the token is provisioned and fail-closed.

### Modified Capabilities

- `live-integration-tests`: the harness environment carries `SENTINEL_CONTROL_TOKEN` for all three services, and test-driven approval flows perform the real CSRF handshake against the live proxy views.

## Impact

- `services/aiops-sentinel/aiops_sentinel/`: `config.py` (CONTROL_TOKEN field), `api.py` (auth dependency on mutator routes), app wiring
- `services/person-api/app/`: `remediation.py` (POST gate), settings (token field), error reporter (presents token to analyze)
- `apps/openwindow/openwindow/`: `config/django_settings.py` (MIDDLEWARE + CSRF), `incidents/views.py` (exemption removal ×4, identifier validation, token forwarding on proxy calls), `templates/incidents/dashboard.html` (CSRF header on fetch)
- `scripts/launch_sentinel_ops.sh` (token generation/export), `scripts/certify.py`, `integration/` harness (env wiring + CSRF handshake)
- Tests across all three services plus the harness; no external dependencies added; no wire contract moves for valid authenticated callers — the auth requirement is additive to every endpoint's contract.