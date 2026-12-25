# live-integration-tests Spec Delta

## ADDED Requirements

### Requirement: Harness teardown cannot orphan the temporary database
The harness session's teardown SHALL be failure-proof with respect to its temporary PostgreSQL database: the drop SHALL execute even when process teardown (`stop_children`) raises, and the two SHALL be ordered and guarded so neither can skip the other. A drop that ultimately fails after its retries SHALL report the orphaned database name loudly in the session summary — an orphan is a visible, named artifact, never a silent leak. Teardown behavior on the clean path is unchanged (children stopped, database dropped).

#### Scenario: A raising stop_children does not skip the drop
- **WHEN** process teardown raises during session teardown (e.g. a child resists SIGKILL and its wait times out)
- **THEN** the temporary database drop still executes and the session ends with the database gone

#### Scenario: An unrecoverable drop names the orphan
- **WHEN** the drop fails on every retry
- **THEN** the session summary reports the orphaned database name so an operator can clean it up deliberately

### Requirement: Approval-path retry tolerates transient analyze failures
The approval-forcing retry loop SHALL treat a non-200 analyze response as a retryable attempt within the budget, not an immediate test failure: a transient 5xx (one real-LLM graph run lost) SHALL be logged with its status and the loop SHALL continue with a fresh attempt. The loop SHALL still fail on budget exhaustion without an `APPROVAL_REQUIRED` outcome, with the failure message carrying the last observed body and a count of tolerated transient failures — tolerance must not mask a genuinely stuck policy path.

#### Scenario: A transient 5xx mid-retry does not fail the test
- **WHEN** one analyze attempt in the retry loop answers 5xx
- **THEN** the attempt is logged and the loop continues; a later 200 with `policy_mode: "APPROVAL_REQUIRED"` returns normally

#### Scenario: Exhausted budget still fails, with the transient count visible
- **WHEN** every attempt within the budget yields a non-approval outcome or a tolerated 5xx
- **THEN** the loop raises with the last observed body and the number of tolerated transient failures — the failure is diagnosable, not silent