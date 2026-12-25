# local-runtime Spec Delta

## MODIFIED Requirements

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