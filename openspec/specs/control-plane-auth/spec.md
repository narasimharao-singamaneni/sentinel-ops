# control-plane-auth Specification

## Purpose
The trust boundary of the three-service control plane: shared-secret authentication for mutating endpoints, browser-origin CSRF protection for the dashboard's mutating proxy views, and outbound identifier validation at the egress boundary — so mutators are authenticated, cross-site posts are rejected, and caller-supplied path segments can never be interpolated into outbound URLs.

## Requirements

### Requirement: Control-plane token
Every mutating endpoint across the three-service control plane SHALL require a shared control-plane secret presented as `Authorization: Bearer <token>`, sourced from the `SENTINEL_CONTROL_TOKEN` environment variable: Sentinel's `POST /api/v1/analyze` (the AUTO path executes inline — analyze is a de facto mutator), Sentinel's approval decision (`POST /api/v1/execute`) and acknowledge routes, Sentinel's operation reconcile/retry routes, and person-api's `POST /api/v1/remediation/{action}`. Read-only endpoints (health, listings, counters, telemetry, dashboard GETs) SHALL NOT consult the token. A caller with a missing or invalid token SHALL receive 401; a service whose token is unconfigured SHALL answer its mutators with 503 and a detail naming the missing environment variable — fail-closed and visible, never a silent 401 that looks like a caller problem. Sentinel's execution handlers and person-api's error reporter SHALL present the token to their mutator targets; the reporter's complete no-op when the Sentinel URL is unconfigured is unchanged (no token needed for a no-op). The MCP mount is out of scope — its localhost-only 421 guard remains its boundary (tokenization deferred with a trigger condition). There are no user accounts: caller identity remains self-declared (`approved_by`, `acknowledged_by`, `DEFAULT_OPERATOR`).

#### Scenario: Mutator without a token is rejected
- **WHEN** a mutating endpoint is POSTed without an `Authorization` header
- **THEN** the response is 401 and no side effect occurs (no handler invocation, no row written)

#### Scenario: Server without a configured token fails closed
- **WHEN** a service's `SENTINEL_CONTROL_TOKEN` is unset and one of its mutators is called
- **THEN** the response is 503 with a detail naming the missing environment variable

#### Scenario: Valid token passes
- **WHEN** a mutator is called with `Authorization: Bearer <configured token>`
- **THEN** the request proceeds exactly as it did before the token existed (unchanged status and body for valid callers)

#### Scenario: Read-only surface is unaffected
- **WHEN** any GET endpoint (health, listings, counters, telemetry, dashboard pages) is called without a token
- **THEN** the response is unchanged — GETs never consult the token

### Requirement: Browser-origin CSRF protection
openwindow SHALL enable Django's `CsrfViewMiddleware`. The four browser-originated proxy views (execute decision, acknowledge, reconcile, retry) SHALL be CSRF-protected — `csrf_exempt` removed, and the dashboard's JavaScript attaches `X-CSRFToken` from the CSRF cookie on every mutating fetch. The three server-to-server routes (ingest, ROI write-back, guarded status route) SHALL keep `csrf_exempt` — machine callers cannot satisfy a cookie-based CSRF layer, and tokenizing them is deferred with a trigger condition, not exempted by oversight. Test-driven approval flows (integration harness, certify runner) SHALL perform the real CSRF handshake against the live proxy views — fetch the page, take the `csrftoken` cookie, send it as the header — no mocks.

#### Scenario: Cross-site POST is rejected
- **WHEN** a POST to a browser-originated proxy view arrives without a CSRF token
- **THEN** the response is 403 and no outbound Sentinel call is made

#### Scenario: Dashboard mutating POST passes
- **WHEN** the dashboard's JavaScript POSTs a decision with the CSRF cookie and `X-CSRFToken` header
- **THEN** the proxy view forwards the decision and the outcome is recorded

#### Scenario: Server-to-server routes are unchanged
- **WHEN** Sentinel POSTs ingest, ROI write-back, or status to openwindow without a CSRF token
- **THEN** the route accepts it exactly as before (201/200 per its contract)

### Requirement: Outbound identifier validation
Proxy views SHALL validate every caller-supplied segment interpolated into an outbound URL against its generator's format BEFORE building the URL: `operation_id` SHALL match `^op-[0-9a-f]{32}$` (the operation-id generator's shape); `thread_id` SHALL match the thread-id generator's verified output shape; action segments SHALL be members of the remediation whitelist. Malformed input SHALL receive 400 naming the offending field, with zero outbound calls.

#### Scenario: Path injection is rejected before egress
- **WHEN** a proxy view is called with `operation_id` set to a traversal payload (e.g. `../../evil`)
- **THEN** the response is 400 naming the field and the outbound-call count is zero

#### Scenario: Well-formed identifiers pass
- **WHEN** a proxy view is called with generator-shaped `operation_id` and `thread_id`
- **THEN** validation passes and the proxy forwards the call