## MODIFIED Requirements

### Requirement: Certification runner
The certification runner SHALL: run all suites through the master runner and record per-suite collected/passed counts; run the 200K loader; run the latency benchmark and SLO gate; run one live DB-timeout E2E injection against a **dedicated certification harness**; compare observed fault evidence with the generated RCA; produce a cumulative time-saved table from incident ROI objects; write `reports/certification-<timestamp>.md`; and exit with a code matching the verdict.

Lifecycle: the runner MUST NOT assume services remain running after the integration suite finishes. After the master suites complete and their harness tears down, the runner MUST start its own dedicated live harness for the certification live-loop section, and its teardown MUST stop all child processes.

Prerequisites: if PostgreSQL is unavailable, the PREFLIGHT section MUST FAIL and the runner MUST exit non-zero. If the LLM is unavailable at `http://127.0.0.1:8000/v1`, the PREFLIGHT section MUST FAIL and the runner MUST exit non-zero. Certification MUST NOT silently PASS when its required live dependencies are absent. (The ordinary integration suite may still skip cleanly when dependencies are absent; certification itself must fail.) Preflight SHALL additionally check: (a) the configured model (`SENTINEL_QWEN_MODEL`, resolved through Sentinel's Settings — the single source of truth) appears in the LLM's served-models listing, with the available listing recorded; (b) the langgraph-trio lockstep (imports + version echo); (c) MCP mount health.

The report MUST contain the sections: PREFLIGHT, TEST SUITES, DATASET LOAD, SLO, LIVE LOOP, EVIDENCE VS RCA, HITL PROOF, CITATION PROOF, MCP CONTRACT, RECONCILE PROOF, TIME SAVED, OVERALL VERDICT.

The HITL PROOF section SHALL run certification with `SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1` — a configuration knob, not a mock — forcing APPROVAL_REQUIRED for a real injected incident, then approve → EXECUTED. The CITATION PROOF section SHALL assert that every cited chunk id in live RCA output exists in the index and every quote matches the chunk body. The MCP CONTRACT section SHALL exercise each read tool in-process and over HTTP. The RECONCILE PROOF section SHALL run one live reconciliation after a real mutating execution in the live loop: `POST /api/v1/operations/{id}/reconcile` invokes the action's declared `reconcile` handler against **live** person-api telemetry, and the recorded verdict (applied / not_applied / unknown) MUST be derived from that real snapshot — `flush_cache` reconciles end-to-end through `/api/v1/telemetry/cache`. The verdict/evidence block SHALL record the model id and the confidence threshold used, so every verdict is attributable to a specific model and posture; preflight SHALL warn (non-fatal) when the previous run's evidence recorded a different model id.

The EVIDENCE VS RCA section MUST compare observed fault evidence (HTTP status, route/path, request id, trace id, `pg_sleep` delay duration, timeout detail when applicable) with generated RCA (root cause, confidence, citation trace-id match, recommended action, whitelist check, ROI summary).

The TIME SAVED section MUST include, per incident: incident id, runbook class (top-cited), manual base minutes, agent seconds, approval-wait seconds, measured tool time, time saved, and the duplicate flag when available — following the v2 ROI shape. When an incident's ROI write-back failed or was not attempted (e.g. its openwindow push failed), it MUST be labeled with its `writeback_status` (`failed` / `not_attempted`) — never shown as a null or a fabricated number — and MUST NOT crash the report.

The verdict MUST be PASS only if every required gate section is green. If any section fails, the verdict MUST be FAIL, the report MUST identify the failing section(s), and the exit code MUST be non-zero.

#### Scenario: All-green run certifies
- **WHEN** PostgreSQL and the LLM are present, the configured model is served, and every gate section passes
- **THEN** the report contains all twelve sections, the verdict is PASS, the evidence records the model id and the threshold used, and the runner exits 0

#### Scenario: Missing model fails preflight
- **WHEN** the configured model is not served by the LLM endpoint and the runner executes
- **THEN** the PREFLIGHT section is FAIL, the verdict is FAIL, and the runner exits non-zero

#### Scenario: HITL proof forces the approval path
- **WHEN** certification runs with the 1.1 confidence threshold
- **THEN** a real injected incident lands in APPROVAL_REQUIRED, is approved, and reaches EXECUTED — recorded in the HITL PROOF section

#### Scenario: Citation proof validates live output
- **WHEN** the live RCA cites runbook chunks
- **THEN** every cited chunk id exists in the index and every quote matches the chunk body, recorded in the CITATION PROOF section

#### Scenario: Reconcile proof derives a verdict from live telemetry
- **WHEN** a real mutating action executes in the live loop and the runner triggers reconciliation of its operation
- **THEN** the verdict comes from the action's declared handler reading live person-api telemetry (not from an invented or hardcoded result), and the RECONCILE PROOF section records the verdict and its evidence

#### Scenario: Missing PostgreSQL fails preflight
- **WHEN** nothing answers PostgreSQL at `localhost:5432` and the runner executes
- **THEN** the PREFLIGHT section is FAIL, the verdict is FAIL, and the runner exits non-zero

#### Scenario: Missing LLM fails preflight
- **WHEN** the LLM at `http://127.0.0.1:8000/v1` is unreachable and the runner executes
- **THEN** the PREFLIGHT section is FAIL, the verdict is FAIL, and the runner exits non-zero

#### Scenario: Any gate failure fails certification
- **WHEN** a gate section fails (e.g. one SLO breach or one missing live incident)
- **THEN** the verdict is FAIL, the report names the failing section(s), and the runner exits non-zero

#### Scenario: Null ROI in the time-saved table is safe
- **WHEN** a certification incident's ROI write-back failed or was never attempted (e.g. its openwindow push failed)
- **THEN** the TIME SAVED table labels that row with its `writeback_status` (`failed` / `not_attempted`) instead of a null or fabricated number, and the report is still written and the verdict computed