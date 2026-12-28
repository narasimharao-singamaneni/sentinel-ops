# Design

## Context

See proposal.md — Why. The mechanisms this design builds on are all verified in
code (line refs as of `main` @ `5095a50`):

- **The settle machinery already exists.** The policy gate's defensive path
  (`graph/nodes.py:622–635`): on resume, if the claimed row is not
  APPROVED/REJECTED, it transitions the operation to EXPIRED (guarded, miss
  tolerated) and routes to finalize. No handler ever runs. The graph already
  knows how to end an expired incident honestly.
- **The only missing piece is a resumer.** The claim SQL
  (`WHERE status='PENDING' AND expires_at > now`) can never land post-TTL, and
  claim-miss paths resume nothing (`api.py:1178`, `api.py:1288`). Comments at
  `api.py:1078` and `api.py:1103` reference a "TTL sweep" that does not exist.
- **Resume call shape** (copy exactly): `api.py:1197–1207` —
  `graph.ainvoke(Command(resume={...}), config={"configurable": {"thread_id": ...}}, durability=DURABILITY)`.
  The resume value validates against `ApprovalDecision` (`graph/state.py:191`)
  at the interrupt boundary.
- **The ROI honesty defect.** `compute_roi` stamps
  `time_saved_minutes = estimate − agent_seconds/60` regardless of outcome
  (`roi.py:139–185`). REJECTED incidents today already claim ~45 phantom
  minutes; settling expired threads naively would inflate the cumulative
  headline by ~500 phantom minutes across the 10 parked demo incidents.
- **Openwindow facts.** Dead-end card branch
  `templates/incidents/_incident_roi.html:27`; include site
  `_incident_row.html:40` passes only `inc.roi` — `policy_mode` and `status`
  are local columns (`incidents/models.py:45,70`), so the pending message
  needs zero cross-service plumbing. Cumulative sum at
  `incidents/views.py:323–328`.
- **Current demo state.** 10 approval rows already EXPIRED (late clicks were
  stamped, claims missed) with 10 threads parked at the interrupt — a
  `status='PENDING'`-only predicate would miss all of them; the recover step is
  what settles today's zombies.

Constraints: `rag_*` tables and `policy.py` untouched; no demo-only shortcuts;
langgraph 1.2.25 (`uv.lock`); suite baseline sentinel 329 passed.

## Goals / Non-Goals

**Goals:**

- Every approval row reaches a terminal state AND its thread reaches a terminal
  graph state — no orphaned checkpoints, no `NEW`-forever incidents.
- The ROI card tells the true lifecycle story for every outcome; non-executed
  outcomes never present savings.
- Cumulative savings counts executed work only.
- Startup recovery settles the existing demo zombies with no DB reset.

**Non-Goals:**

- Per-row TTL countdown on pending cards (needs the approval feed joined per
  row; deferred — the pending message carries no clock).
- The 180-min fallback label fix (separate deferred change).
- Changing claim/execute/acknowledge wire contracts or the gate's decision
  semantics — the row decides, exactly as today.
- Zeroing `time_saved_minutes` at computation time (see D5).

## Decisions

### D1 — The sweep supplies a resumer; the gate's defensive path supplies the lifecycle

The sweeper resumes parked threads with a synthetic negative decision
`{"approved": False, "approved_by": "system:approval-sweep", "note": "TTL
expired — no decision within window"}`. Everything downstream — operation
expiry, routing to finalize, ROI write-back — is existing behavior.

```mermaid
graph TD
  S["Approval sweep<br/>(startup pass + background task)"] --> P{"row PENDING<br/>AND expires_at ≤ now?"}
  P -->|yes| M["settle: expire_pending_approval<br/>+ guarded operation → EXPIRED<br/>(existing guarded fns)"]
  M --> R
  P -->|no| Q{"row EXPIRED / ACKNOWLEDGED<br/>AND thread still parked<br/>on the gate interrupt?"}
  Q -->|yes — recover| R["resume: graph.ainvoke(Command(resume=<br/>{approved: false, approved_by: system, note}),<br/>thread_id, durability=DURABILITY)"]
  Q -->|no| Z["skip"]
  R --> G["gate defensive path nodes.py:622<br/>row is EXPIRED → operation EXPIRED → finalize"]
  G --> F["compute_roi + checked write-back<br/>outcome stamped non-executed"]
```

**Why over alternatives:**

- *Sweeper writes the incident/ROI directly, abandons the thread* — breaks
  checkpoint consistency (thread parked forever = the original disease) and
  forks lifecycle logic into a second writer.
- *Route expired resumes through the normal decision path* — impossible by
  design: the execute endpoint is the sole claim writer, and post-TTL claims
  must keep failing. The defensive path IS the sanctioned post-TTL outcome.

### D2 — Parked detection via langgraph state API, pinned by test first

`graph.aget_state(config)` and inspect for pending interrupts (langgraph
1.2.25). This is the one memory-derived assumption in the plan — the first
implementation task pins the exact API surface against the installed version
before anything rides on it. Fallback if the surface differs: settle-row +
checkpoint-existence heuristic (row terminal AND checkpoint present AND no
execution record ⇒ parked).

### D3 — Triggers: startup pass + 60s background task

Startup pass runs in lifespan beside `sweep_crash_window` (`api.py:152`); the
background task uses `APPROVAL_SWEEP_INTERVAL_SECONDS: int = 60` (env
`SENTINEL_APPROVAL_SWEEP_INTERVAL_SECONDS` via the `SENTINEL_` prefix; ≤ 0
disables periodic, startup still runs). TTL is 30 minutes, so 60s granularity
is ample and the startup pass — not the timer — is what makes restart recovery
instant. **Rejected alternative:** GET-piggyback sweeping — writes belong in a
task, not a read endpoint; a dashboard poll would then decide incident
lifecycle as a side effect.

### D4 — Outcome derived at finalize from existing state; no gate return-value change

`finalize`/`compute_roi` derive `outcome` from state the graph already carries:
`execution` present → `executed`; claimed `approved == False` → `rejected`;
MANUAL_REVIEW policy → `manual_review`; APPROVAL_REQUIRED with no claimed
decision (incl. sweep-settled) → `expired`; else → `not_executed`. Keeping the
graph diff minimal protects the just-landed `llm-output-boundary` work in
`state.py`/`client.py`. **Legacy rule:** roi rows without `outcome` are treated
as executed — demo incidents #1/#9 and any pre-change rows keep counting.

### D5 — Non-executed savings are suppressed at presentation, not zeroed at computation

`time_saved_minutes` keeps its formula for every outcome; the card suppresses
the headline for non-executed outcomes and the cumulative chip sums executed
(or outcome-absent) only. Agent time stays visible — that work was real.
**User-confirmed** (vs. alternatives):

- *Zero at computation* — destroys the audit trail (agent_seconds vs. estimate
  remain meaningful even when nothing ran) and changes wire semantics for a
  rendering concern.
- *Write no ROI row for non-executed* — pushes the message problem back onto
  openwindow, which would then need Sentinel's approval state per row (N+1
  cross-service plumbing this design avoids).
- *Keep numbers as-is (REJECTED behavior unchanged)* — leaves phantom savings
  in the headline; rejected by user decision.

### D6 — ACKNOWLEDGED rows are in sweep scope

`acknowledge_core` explicitly leaves the graph parked. If the sweep skipped
ACKNOWLEDGED rows, acknowledged incidents would be new zombies — the exact
class of bug this change eliminates. The defensive path treats a non-APPROVED
/REJECTED row identically, so scope inclusion is free.

## Risks / Trade-offs

- [langgraph 1.2.25 interrupt-introspection surface differs from assumption] →
  D2 fallback heuristic + the API pin is the FIRST task, before dependent
  tasks.
- [Resume storm on a large settled backlog] → bounded by retention window;
  each resume runs the defensive path only (no handler, no side effects);
  per-sweep structured log lines make the burst visible.
- [Race: click lands between sweep query and resume] → claim SQL is atomic;
  post-sweep clicks get `ALREADY_DECIDED`/`EXPIRED` unchanged; contract test
  pins it.
- [Background task exception kills the app] → catch-all per sweep: log and
  continue; startup pass failure logs but never blocks boot.
- [Legacy rows miscounted after the filter lands] → outcome-absent = executed
  rule with an explicit test; demo's two real incidents keep counting.
- [Demo data mutation on restart] → the 10 zombies settling on first restart
  IS the desired honest outcome (user-confirmed); success-story recording
  reset stays a separate decision.

## Migration Plan

1. Land the change; no DB migration required (approvals table already carries
   every status used; ROI `outcome` is additive JSON).
2. First restart after deploy: the startup sweep recovers the 10 parked demo
   threads (rows already EXPIRED) and any newly expired PENDING rows settle on
   their next sweep tick.
3. Rollback: revert the code — parked threads re-park harmlessly (rows stay
   terminal; nothing is lost); old openwindow templates ignore `outcome`.

## Open Questions

None — the three load-bearing decisions (non-executed treatment, cumulative
filter, sequencing) are user-confirmed; the remaining unknown (langgraph API
surface) is resolved by a pinned test, not a decision.