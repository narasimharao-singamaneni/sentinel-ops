## ADDED Requirements

### Requirement: Launcher applies migrations before serving
The local launch script SHALL apply openwindow's database migrations (`manage.py migrate --noinput` against the configured database — SQLite by default) before starting any service, so a fresh checkout with no existing database boots to a working dashboard instead of 500s. The migrate step MUST be idempotent (a no-op when already migrated) and MUST fail the launch with a clear message when it errors.

#### Scenario: Fresh checkout boots clean
- **WHEN** the launcher runs on a checkout with no openwindow database
- **THEN** migrations apply and the dashboard serves without database errors

#### Scenario: Repeat launch is a no-op
- **WHEN** the launcher runs again after a successful boot
- **THEN** the migrate step reports nothing to apply and the stack starts normally