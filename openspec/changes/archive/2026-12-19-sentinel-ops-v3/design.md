# Design

## Context

See proposal.md — Why. Constraints that shape the approach:

- The v2 wire contracts are frozen and certified: the flat `AnalyzeResponse` shape, the `POST /api/v1/execute` claim semantics, and the `GET /api/v1/executions` field set. v3 changes are additive only; no frozen contract moves.
- Sentinel's graph runs correlate → diagnose_rca → policy_gate → (execute) → finalize. The ingest push lives at the end of diagnose today; the policy outcome exists only at the gate; APPROVAL_REQUIRED parks the thread at an `interrupt()` inside the gate.
- ROI math lives in `aiops_sentinel/roi.py::compute_roi`; the `RoiReport` field set is spec-frozen (v3 changes the *math*, not the shape).
- openwindow is Django (SQLite by default). The dashboard is one server-rendered template with inline JS polling `GET /dashboard/data/` plus server-side proxy views for approvals/operations/decisions. The offline-friendly assets rule (no CDN, no external fonts/scripts) is a hard constraint on the redesign.
- No browser-level test infrastructure exists today; the suite is pytest per service plus the live harness.

## Goals / Non-Goals

**Goals:**

- The dashboard tells the operator the truth: v2 citation/ROI fields render, numbers are sign-aware, and MANUAL_REVIEW incidents are visibly flagged with their reason.
- ROI is honest for backfilled events (wall time from server-receive) and for low-confidence RCA (confidence-scaled credit).
- The visual redesign reads as a control desk while preserving the accessibility floor and the offline-assets rule.
- A fresh checkout boots to a working dashboard; the test net catches this defect class (wrong field names in the template, dishonest ROI math).

**Non-Goals:**

- No change to the policy decision table, remediation whitelist, approval lifecycle, or execute claim semantics.
- No new dependencies; no browser-automation infrastructure (deferred with a trigger, see D6).
- No backfill or recomputation of ROI already stored on existing incidents.
- No scaling, multi-region, or performance work.

## Decisions

### D1 — `agent_seconds` measures from server-receive, not the event stamp

Both graph entry points stamp `received_at` (server clock) at entry: `api.py::analyze_endpoint` and `cli.py::cmd_analyze` — the CLI builds its own initial state (thread_id + incident only), so without a stamp there it would pass `received_at` missing straight into `compute_roi`. `GraphState.received_at` gets a clock-based `default_factory` fallback so a future entry point that forgets the explicit stamp still measures from construction time (honest) instead of crashing on None. `compute_roi` measures `agent_seconds = finalize − received_at`. The event's `timestamp` is never a measurement basis, so stale or future stamps cannot book hours of "agent time"; for live events `received_at` ≈ the event instant, so live behavior is unchanged.

*Alternatives considered:* clamping the stamp delta at a ceiling (masks backfill, still wrong on the stored number); measuring from openwindow's `created_at` (forbidden — the spec bars fabricating ROI from tracker state); relying on the `default_factory` alone without explicit stamps in both entry points (construction-time fallback is acceptable but the explicit stamp is the contract — the factory is the safety net, not the mechanism).

### D2 — confidence credit scales with confidence: `60 × conf`

The adjustment factor's confidence term becomes `60 × conf` minutes of credit (conf 0.0 earns zero). Replaces `60 × (1 − conf)`, which paid a failed RCA for its failure. Chosen by the operator after reviewing keep-and-document / drop / defer alternatives; ROI unit tests are rewritten to assert the scaled credit.

### D3 — the ingest push moves to the policy gate, before the interrupt

The policy outcome is decided at the gate, so the diagnose-stage push cannot carry it. Moving the push *after* the gate would lose pending-approval incidents entirely (the thread parks at `interrupt()` before any post-gate code runs). Pushing *from the gate* — after the outcome is decided and the approval row written, before the interrupt — gives every policy path exactly one push with `policy_mode` + `policy_reason` attached, including incidents visible on the dashboard while their approval is pending.

**Replay guard.** LangGraph re-executes an interrupted node from the top on `Command(resume=...)`. The gate's writes are insert-if-absent, so row state is already replay-safe — but the best-effort ingest push is an HTTP side effect and would fire again: an operator approving after the 10-minute ingest dedupe window (within the 30-minute approval TTL) would create a duplicate incident. The push is therefore guarded at node entry: before any write of this execution, check for a prior approval or operation row for the `thread_id` — present → resume replay → skip the push; absent → initial entry → proceed. The check is an explicit entry read rather than reusing the operation insert's `_inserted` return, because MANUAL_REVIEW returns before that insert; the entry check covers all three policy outcomes uniformly. (AUTO and MANUAL_REVIEW never interrupt, so the guard is vacuous on those paths — harmless, and it covers any future path that adds an interrupt after the push.) Pinned by a `test_hitl.py` test: resume an APPROVAL_REQUIRED thread and assert the ingest POST fires exactly once across both executions.

```mermaid
flowchart TD
  A["POST /api/v1/analyze · CLI analyze"] -->|stamp received_at| B[correlate]
  B --> C[diagnose_rca]
  C --> D{"policy_gate entry: prior approval/operation row for thread_id?"}
  D -->|"no — initial entry"| E{APPROVAL_REQUIRED?}
  D -->|"yes — resume replay"| SKIP["skip ingest push"]
  E -->|yes| F[write approval row PENDING]
  F --> G["push incident + policy fields (best effort)"]
  G --> H["interrupt() — park thread"]
  H -->|"Command(resume=...) re-executes node from top"| D
  E -->|no| G2["push incident + policy fields (best effort)"]
  G2 --> I{AUTO?}
  I -->|yes| J[execute inline]
  I -->|MANUAL_REVIEW| K[finalize]
  J --> K
  K --> L["compute_roi: agent = finalize − received_at; credit = 60 × conf"]
  L --> M["write-back POST /api/v1/incidents/{id}/roi"]
```

*Alternatives considered:* a post-gate patch endpoint for the policy fields (new route, and APPROVAL_REQUIRED incidents still miss the badge until resumed); piggybacking policy fields on the ROI write-back (same gap — finalize never runs on the interrupted path); reusing the operation insert's `_inserted` flag as the replay guard (does not cover MANUAL_REVIEW, which returns before the insert).

### D4 — openwindow stores policy fields as nullable columns, one migration

`Incident.policy_mode` (choices `AUTO`/`APPROVAL_REQUIRED`/`MANUAL_REVIEW`, null default) and `Incident.policy_reason` (text, null default) in a single additive migration. The ingest view accepts both as optional (absent → null, creation otherwise identical); `/dashboard/data/` passes both through raw, like roi and citations. No dedupe-window or status semantics change.

### D5 — dark theme as design tokens on the existing template, not a framework

The redesign stays one Django template with inline CSS/JS (offline rule; no build step). A token layer on `:root` (surfaces, borders, text, status colors, chart accents) carries the dark palette; regions are rebuilt to the approved mockup: top bar with connection/health/cadence pills, KPI cards with sparklines, filterable incident/approval table, collapsible history drawers.

- **Sparklines** draw from an in-memory ring buffer of counts accumulated per poll — empty until two samples exist. No fabricated history; a reload resets the buffer (accepted: decoration, not data).
- **Filter tabs and search** filter the already-fetched rows client-side (All / Pending Approval / Auto-Triage / History partition by policy mode and lifecycle); no new endpoints.
- **The incident table is strictly read-only** — no row carries an Approve, Reject, Acknowledge, or any other mutating control. The Approval Queue proxy section remains the sole decision surface (frozen v2 contract), and the Reconciliation queue keeps its reconcile/retry controls. The redesign changes how decisions are *presented*, not *where they are made*.
- **Drawers** are button toggles with `aria-expanded`, keeping the aria-live and focus floors; poll-failure lines stay plain text.

### D6 — rendering contract is tested at payload + source level; browser smoke deferred

The class of defect that shipped (`trace — span —`) is a template reading fields the endpoint never sends. The contract test therefore asserts (a) `/dashboard/data/` serves exactly the v2 field names for a seeded incident with roi + citations + policy fields, and (b) the template source contains the v2 accessors and none of the v1 names (`source`, `snippet`, `runbook_class`, `tool_time_minutes`). A browser-level smoke test is deferred: **trigger — add Playwright (or equivalent) when a rendering defect escapes the suite again.** Proportional for an internal ops dashboard with no browser infra today.

### D7 — the launcher migrates before serving

`scripts/launch_sentinel_ops.sh` runs `manage.py migrate --noinput` for openwindow's configured database before starting services; idempotent, and a migrate failure aborts the launch with a clear message.

## Risks / Trade-offs

- [Push relocation changes when incidents land] → Same request, same best-effort semantics; a gate crash before the push loses the incident exactly as a diagnose crash does today, and the push is wrapped best-effort so it can never 5xx the analysis.
- [Formula change splits ROI numbers across versions] → Stored rows keep their old numbers; the cumulative chip sums stored values and will mix formulas across the v3 boundary. Accepted and documented; no backfill (a recomputed history would rewrite auditable records).
- [Dark palette risks contrast regressions] → Status stays text-not-color-only, focus styles preserved, and the keyboard-approval scenario is asserted under the theme.
- [Sparklines vanish on reload] → Accepted; they are decoration over a session buffer, and the spec forbids fabricated history.
- [Migration on a dev SQLite with existing data] → Additive nullable columns, no data rewrite; rollback is `manage.py migrate incidents <previous>`.
- [Replay guard assumes the row writes happen after node entry] → The guard reads before this execution's writes, so initial entry always sees no rows; the ordering is pinned by the `test_hitl` resume test (exactly one ingest POST across both executions) and the existing gate-purity regression guard.
- [The CLI `default_factory` could mask a forgotten explicit stamp] → Accepted: a construction-time fallback still measures from ≈request time (honest, never event-stamp-based); both entry points stamp explicitly and unit tests pin each.

## Migration Plan

1. Additive migration for `policy_mode` / `policy_reason` (nullable, no data rewrite).
2. Launcher gains the migrate step; existing dev databases migrate as a no-op.
3. Rollback: reverse the migration; Sentinel changes are additive on the wire, so an older openwindow ignores unknown ingest fields only if it tolerates them — the ingest view is updated in lockstep in the same change, so no split-brain window exists in this single-repo stack.

## Open Questions

- Should approval-queue rows also carry the manual-review badge, or is the incident table the only surface for now? (Incident table only in v3; queue surface can follow without spec change.)
- Exact partition rule for the History tab on incidents with a settled decision but no operation row (deferred to implementation; spec wording is intentionally loose).