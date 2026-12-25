## MODIFIED Requirements

### Requirement: Master runner registration
The integration suite SHALL be registered in the master test runner with a long timeout (900 s), SHALL skip cleanly when its external dependencies are absent (keeping CI green), and the runner's suite list SHALL include the v2 unit suites (`test_graph`, `test_hitl`, `test_rag`, `test_policy`, `test_operations`, `test_api_contract`, `test_tools_mcp`) alongside the existing unit suites, all remaining green. The runner's per-suite timeout SHALL be enforceable: the budget applies to the whole child run — output is read under a deadline, never by a blocking read-til-EOF that defers the timeout past the child's lifetime — and a suite exceeding its budget SHALL have its entire process group killed and be reported TIMEOUT. A timed-out suite SHALL NOT leave child processes alive holding ports 8001-8003: the next suite's port-availability guard would otherwise fail through orphans from the previous one.

#### Scenario: Runner includes the live suite
- **WHEN** the master runner is executed
- **THEN** it runs all suites including the integration suite (pass-or-skip, never failing from configuration) and the v2 unit suites, with the existing unit suites passing

#### Scenario: A hung suite times out and is killed
- **WHEN** a registered suite hangs with its stdout open past its budget
- **THEN** the runner reports TIMEOUT within the budget, the suite's process group is killed, and no child process survives holding a port for the next suite

## ADDED Requirements

### Requirement: Chaos harness signal honesty
The chaos harness's per-scenario signal field SHALL be an honest declaration: named `expected_signals` and documented as expected signals keyed to the scenario's observable outcome, validated by the test suite against the real span exporter — the harness SHALL NOT present hardcoded literals as harness-detected telemetry. Harness tests SHALL verify each scenario's claims against real telemetry: where a scenario runs against the instrumented app with the in-memory span exporter, the test SHALL assert the exported spans corroborate the scenario's claimed outcome (status codes, duration evidence) and that the declared expectations match that reality for the observed path. Assertions that cannot fail (tautologies) SHALL NOT appear in the harness tests. The runbook RAG corpus's chaos_signature extraction SHALL read the same declared literals from the scenario bodies (extraction is value-based, key-agnostic), its chunk metadata SHALL use the same honest naming, and a guard test SHALL keep the corpus and the renamed harness contract in sync.

#### Scenario: Declared expectations are backed by telemetry
- **WHEN** a scenario test runs the scenario against the instrumented app and inspects the exported spans
- **THEN** the exported spans corroborate the scenario's claimed outcome and the declared `expected_signals` match that telemetry for the observed path

#### Scenario: A falsified claim fails the suite
- **WHEN** a scenario's declared outcome contradicts the telemetry the app actually produced (e.g. a 503 outcome claimed where the app returned 200)
- **THEN** the harness test fails — the assertions verify telemetry, not harness literals against themselves

#### Scenario: Corpus extraction stays in sync
- **WHEN** the runbook corpus is rebuilt from the renamed harness
- **THEN** the chaos_signature chunks still carry the declared signals under the honest meta naming, and the corpus test suite is green