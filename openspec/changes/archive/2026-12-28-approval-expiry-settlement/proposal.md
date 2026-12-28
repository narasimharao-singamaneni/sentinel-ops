# Proposal

## Why

An approval that expires is never settled: the claim protocol correctly refuses a
post-TTL decision, but nothing ever resumes the parked graph thread — the "TTL
sweep" that the `rca-pipeline` spec ("Durable approvals and HITL resume") and the
code comments (`api.py`) both reference does not exist. Expired incidents stay
`NEW` forever with orphaned checkpoints, no ROI row, and a dead-end
"time saved: unavailable" card. Alongside it, `compute_roi` stamps
`time_saved_minutes` regardless of outcome, so a REJECTED incident already claims
~45 minutes of "savings" for work that never ran — and settling expired threads
naively would inflate the cumulative headline with phantom minutes across every
expired incident. The demo stack is currently sitting on 10 of these zombie
threads.

## What Changes

- **Approval sweep (Sentinel):** a settle-and-resume sweep that (a) marks
  PENDING rows past TTL as EXPIRED (reusing the existing guarded
  `expire_pending_approval` + operation transition) and (b) resumes threads
  parked behind settled-but-never-executed rows (EXPIRED, and ACKNOWLEDGED —
  acknowledge explicitly leaves the graph parked) via the gate's existing
  defensive path, so the graph reaches `finalize` and gets an honest ROI row.
  Runs at startup and as a background task (new
  `SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS` knob, default 60). The sweep never
  decides anything — the row decides, exactly as the claim protocol dictates.
- **ROI `outcome` field (Sentinel):** the ROI object gains an additive
  `outcome` (`executed | rejected | expired | manual_review | not_executed`),
  derived in finalize from state the graph already carries.
- **Outcome-aware ROI card (openwindow):** non-executed outcomes render an
  outcome line ("approval expired — no decision within the TTL window;
  remediation never ran") and suppress the time-saved headline; an incident
  pending approval (no ROI + `policy_mode=APPROVAL_REQUIRED`) renders a
  meaningful pending message instead of "unavailable". Legacy ROI rows without
  an `outcome` field are treated as executed (backward compatible).
- **Cumulative savings (openwindow):** the header chip sums executed outcomes
  only — expired/rejected/manual-review incidents contribute 0.
- **Docs:** the "TTL sweep" references become true; ROI card semantics and the
  outcome field are documented (USER_GUIDE, architecture).

No breaking changes: the ROI payload is additive, the execute/acknowledge wire
contracts and the claim protocol are untouched, and the sweep is a new caller of
existing guarded store functions.

## Capabilities

### New Capabilities

(none — this modifies durable behavior within existing capabilities)

### Modified Capabilities

- `rca-pipeline`: "Durable approvals and HITL resume" gains the approval sweep —
  expired PENDING rows are settled and parked threads behind settled
  never-executed rows are resumed to a terminal lifecycle (the referenced TTL
  sweep becomes real). "Per-incident ROI time saved" gains the additive
  `outcome` field with non-executed semantics.
- `incident-dashboard`: "Time-saved visualization" gains outcome-aware card
  rendering (outcome line, suppressed time-saved headline for non-executed
  outcomes) and a pending-approval message replacing the dead-end "unavailable"
  card. "Summary counts" cumulative time saved sums executed outcomes only.

## Impact

- **Sentinel:** `store/approvals.py` (expired-row query), new sweep orchestration
  wired into `api.py` lifespan (startup pass + background task), `config.py`
  (interval knob), `roi.py` (outcome derivation on `RoiReport`); `graph/nodes.py`
  touched only if outcome plumbing demands it — derivation in finalize/compute_roi
  from existing state is preferred.
- **Openwindow:** `templates/incidents/_incident_roi.html` (outcome/pending
  branches), `_incident_row.html` (include site passes policy/status),
  `incidents/views.py` (cumulative filter).
- **Docs:** `USER_GUIDE.md`, `docs/dev/architecture.md`.
- **Tests:** sweep unit tests (settle/recover/skip/idempotence, injected clock),
  late-click-after-sweep contract test, outcome-derivation matrix, Django
  template tests for the card matrix.
- **Constraints honored:** `rag_*` tables and `policy.py` untouched; execute
  endpoint responses unchanged; no demo-only shortcuts.
- **Demo data:** the 10 currently parked zombie threads settle on first restart
  after this ships — no DB reset needed for an honest dashboard; the
  success-story recording reset remains a separate decision.