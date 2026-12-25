# Design

## Context

See proposal.md — Why. Constraints that shape the approach:

- The stack is loopback, single-operator (M9's standing rationale): this is a real boundary but not a multi-tenant one. The fix must close the hole without importing account infrastructure the decision explicitly excluded ("no user accounts").
- All three services already read cross-service env vars by the `SENTINEL_` name precedent: person-api reads `SENTINEL_URL`, openwindow reads `SENTINEL_URL`. Sentinel's own settings use `env_prefix="SENTINEL_"` (`config.py:20`).
- Every openwindow POST view currently carries `@csrf_exempt` (`views.py:23,119,249,480,534,647,672`). Three are server-to-server (Sentinel → openwindow: ingest, ROI write-back, guarded status route); four are browser-originated proxies (execute/acknowledge/reconcile/retry).
- Identifier formats are generator-defined: operation ids are `op-` + `uuid4().hex` (`store/operations.py:48-49` → `^op-[0-9a-f]{32}$`); thread ids are `_thread_id_for(fingerprint)` (`api.py:657-662`) → `incident-{sha256(fingerprint)[:16]}-{uuid4().hex[:8]}` — the generator hashes the fingerprint string, so every fingerprint shape yields one uniform output: `^incident-[0-9a-f]{16}-[0-9a-f]{8}$` (verified at planning time; the implementation pins the pattern to it).
- The MCP mount already rejects non-localhost Host headers with 421 (spec: "MCP tool surface").

## Goals / Non-Goals

**Goals:**

- No unauthenticated caller can trigger a side effect (remediation, approval decision, reconciliation, retry, analysis that can auto-execute) on any of the three services.
- Browser-originated mutating POSTs to openwindow are CSRF-protected; server-to-server routes keep working unchanged.
- No caller-controlled string is interpolated into an outbound URL without validation.
- The whole stack boots with one token: launcher-generated, exported once, consumed by all services, harnesses, and callers.

**Non-Goals:**

- No user accounts, sessions, or per-operator identity (`DEFAULT_OPERATOR` stays — identity remains self-declared, as today).
- No tokenization of the MCP mount or of openwindow's server-to-server routes (deferred with triggers, D5).
- No TLS, no mTLS, no rotation machinery (loopback, single secret per launch).
- No rate limiting (M9's stance — see v6's design; triggers documented there).

## Decisions

### D1 — One shared secret via `SENTINEL_CONTROL_TOKEN`, presented as `Authorization: Bearer`

A single env var read by all three services (Sentinel: settings field `CONTROL_TOKEN` under its `SENTINEL_` prefix; person-api and openwindow: explicit `SENTINEL_CONTROL_TOKEN` reads, following the existing `SENTINEL_URL` cross-service precedent). Callers present it as `Authorization: Bearer <token>` on every mutating request.

*Alternatives considered:* per-service secrets (three values to provision and rotate for a loopback trio — more machinery, same boundary); a custom header (`X-Control-Token` — works, but Bearer is the conventional scheme and curl-friendly: `curl -H "Authorization: Bearer $T"`); mTLS (far heavier than the threat); accounts (explicitly excluded by the operator decision).

**Fail-closed semantics:** server-side token unconfigured → mutators answer **503** with a detail naming the missing config (a misconfiguration must be visible, not a silent 401 that looks like a caller problem); caller token missing or mismatched → **401**. The hand-written bearer comparisons use `hmac.compare_digest` (constant-time — free hardening for a secret check; Django's CSRF layer already compares its cookie token internally). Read-only GETs never consult the token.

### D2 — The mutating surface includes `POST /api/v1/analyze`

Analyze is not a "safe" POST: at confidence ≥ threshold with a verified citation, the AUTO path executes remediation inline. Excluding analyze would leave the highest-impact mutator unauthenticated. The tokened set: Sentinel `POST /api/v1/analyze`, the approval decision/acknowledge routes, operation reconcile/retry; person-api `POST /api/v1/remediation/{action}`. Everything else (health, listings, telemetry, counters, `GET /dashboard/*`) stays open.

*Consequence:* person-api's error reporter must present the token when posting analyze events; when the Sentinel URL is unconfigured the existing no-op behavior is unchanged (no token needed for a no-op).

### D3 — CSRF split: middleware on, four views tokened, three exempt

`CsrfViewMiddleware` joins a new `MIDDLEWARE` list in `django_settings.py`. The four browser-originated proxy views lose `@csrf_exempt`; the dashboard JS attaches `X-CSRFToken` from the cookie on every mutating fetch. The three server-to-server views keep `@csrf_exempt` — Django's CSRF layer cannot serve machine callers, and tokenizing them is D5-deferred, not exempted-by-oversight.

*Alternatives considered:* exempting the proxies too and relying on the Sentinel token alone (leaves the CSRF hole open at the browser boundary — the whole point); per-view `csrf_protect` without middleware (same outcome, less standard, no Origin checking).

**Harness consequence:** the integration suite and certify runner approve "through openwindow's approval queue (proxy view)" — those POSTs now need the real handshake: fetch the dashboard page, take the `csrftoken` cookie, send it as `X-CSRFToken`. This is real protocol (the suite's zero-mocks rule is untouched — the token comes from the live service, not a double).

### D4 — Validate every interpolated segment against its generator's format

`_operation_action` (`views.py:596-602`) currently checks only "non-empty string" before the f-string URL build at `:612`. Each interpolated segment gets a pattern pinned to its generator: `operation_id` → `^op-[0-9a-f]{32}$`; `thread_id` → the `_thread_id_for` output shape (verified against the generator at implementation time); action strings → whitelist membership (policy's whitelist — the single source v5 establishes; until v5 lands, the existing policy whitelist constant). Malformed → 400 with the offending field named, zero outbound calls. The validation is a proxy-view concern; Sentinel's own routes keep their existing path-parameter handling.

### D5 — Deferred with triggers

| Deferred | Trigger to revisit |
|---|---|
| Token on the MCP mount | MCP ever binds beyond loopback, or a non-localhost consumer appears |
| Token on openwindow's server-to-server routes (ingest, ROI write-back, status route) | openwindow ever binds beyond loopback, or multi-host deployment is contemplated |
| User accounts / operator identity | Multi-operator use, or an audit requirement for attributable decisions |
| Rate limiting | See v6's design (M9 stance): non-loopback exposure, multi-operator load, or observed abuse |

```mermaid
flowchart LR
  subgraph browser["Operator browser"]
    JS["Dashboard JS<br/>X-CSRFToken header"]
  end
  subgraph ow["openwindow :8003"]
    PX["Proxy views<br/>execute / acknowledge<br/>reconcile / retry<br/>(CSRF-protected, id-validated)"]
    S2S["Server-to-server routes<br/>ingest · roi · status<br/>(csrf_exempt, D5-deferred token)"]
  end
  subgraph sent["Sentinel :8001"]
    MUT["Mutators: analyze · approvals<br/>operations reconcile/retry<br/>(Bearer token required)"]
    MCP["MCP mount /mcp<br/>(localhost-only 421, D5-deferred)"]
  end
  subgraph pa["person-api :8002"]
    REM["POST /api/v1/remediation/{action}<br/>(Bearer token required)"]
  end
  JS -->|"CSRF token"| PX
  PX -->|"Bearer SENTINEL_CONTROL_TOKEN"| MUT
  SENTREP["person-api error reporter"] -.->|"Bearer"| MUT
  MUT -->|"Bearer"| REM
  SENTGRAPH["Sentinel graph"] -.->|"status write-back"| S2S
```

## Testing strategy

- Per-service unit tests: 401 (missing/wrong token), 503 (server unconfigured), 200 (valid token) on each mutator; GETs unaffected.
- openwindow: CSRF 403 without token / pass with token on the four proxy views; the three exempt routes accept CSRF-less POSTs; malformed `operation_id` → 400 with an outbound-call counter asserting zero calls.
- Harness/certify: the existing live loops pass unchanged in behavior — the token and CSRF handshake are wiring, and the live suite is the integration test for this change.
- Manual: `curl` a mutator without the header → 401; browser approve/reject/acknowledge/reconcile/retry still work end-to-end.