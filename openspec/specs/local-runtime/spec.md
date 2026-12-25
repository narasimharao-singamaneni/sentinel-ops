# local-runtime Specification

## Purpose
The local development runtime: the launch and teardown scripts that bring the full stack up on a fresh checkout — database migrations, service processes, and control-plane configuration — so the stack boots to a working state with one command and shuts down cleanly.

## Requirements

### Requirement: Launcher applies migrations before serving
The local launch script SHALL apply openwindow's database migrations (`manage.py migrate --noinput` against the configured database — SQLite by default) before starting any service, so a fresh checkout with no existing database boots to a working dashboard instead of 500s. The migrate step MUST be idempotent (a no-op when already migrated) and MUST fail the launch with a clear message when it errors.

#### Scenario: Fresh checkout boots clean
- **WHEN** the launcher runs on a checkout with no openwindow database
- **THEN** migrations apply and the dashboard serves without database errors

#### Scenario: Repeat launch is a no-op
- **WHEN** the launcher runs again after a successful boot
- **THEN** the migrate step reports nothing to apply and the stack starts normally

### Requirement: Launcher failure atomicity
The launcher SHALL treat a port collision as a fault unless the holder is verifiably the expected service: an occupied port SHALL be confirmed by the holder answering that service's expected health endpoint, and the launch SHALL abort — naming the port, the expected service, and exit non-zero — when the holder fails that check or answers with a different service's identity. A service that fails to become ready SHALL trigger rollback of every service this run started (terminated via their pidfiles, pidfiles removed); the launcher SHALL exit non-zero and MUST NOT print the stack-running banner on any partial failure. A SIGINT or SIGTERM received while the launcher waits for readiness SHALL trigger the same rollback before the launcher exits — the launcher MUST NOT die on a signal leaving services it started running. A clean launch is unchanged: all three services ready, banner printed, pidfiles and logs in the state directory.

#### Scenario: An unknown port holder aborts the launch
- **WHEN** a required port is occupied by a process that does not answer the expected service's health endpoint
- **THEN** the launcher names the port and the expected service, exits non-zero, and starts nothing further — the stack is never declared running over a foreign holder

#### Scenario: Readiness failure rolls back the partial stack
- **WHEN** a started service fails to become ready within its deadline
- **THEN** the services this run already started are terminated and their pidfiles removed, the launcher exits non-zero, and no stack-running banner is printed

#### Scenario: A signal during readiness rolls back
- **WHEN** SIGINT or SIGTERM arrives while the launcher is waiting for a service to become ready
- **THEN** the services this run already started are terminated via their pidfiles and their pidfiles removed, the launcher exits non-zero, and no stack-running banner is printed

#### Scenario: Clean launch is unchanged
- **WHEN** all ports are free (or held by the expected services) and every service becomes ready
- **THEN** the launcher behaves exactly as before: banner printed, pidfiles and logs in the state directory, stop script unchanged