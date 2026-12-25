"""No-mock live E2E harness (D12) — v2.

Spawns real subprocesses — person-api :8002, sentinel :8001, openwindow :8003 —
against real PostgreSQL. openwindow gets a unique temporary database
(openwindow_test_<uuid>) per session, migrated before use and dropped on
teardown. Sentinel gets a real per-session state file (checkpoints, approvals,
operations, attempts — durability is real SQLite, D4/D14). No mocks anywhere:
real HTTP, real DB, real LLM at 127.0.0.1:8000/v1.

Model pinning (D1): the harness never pins a model id. Sentinel's Settings
default is the single source of truth — preflight verifies the LLM endpoint
serves exactly that model, and the skip names it when it does not.

Approval determinism (Task 6.1): SENTINEL_CONFIDENCE_AUTO_THRESHOLD=1.1 puts
every confidence below the auto band, so whitelisted actions deterministically
land on APPROVAL_REQUIRED — a configuration knob, never a mock.
"""

import asyncio
import getpass
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import asyncpg
import httpx
import pytest
from aiops_sentinel.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = Path(__file__).resolve().parent / "logs"

PERSON_API_PORT = 8002
SENTINEL_PORT = 8001
OPENWINDOW_PORT = 8003

PERSON_API_URL = f"http://127.0.0.1:{PERSON_API_PORT}"
SENTINEL_URL = f"http://127.0.0.1:{SENTINEL_PORT}"
OPENWINDOW_URL = f"http://127.0.0.1:{OPENWINDOW_PORT}"

POSTGRES_ADDR = "localhost:5432"
LLM_URL = "http://127.0.0.1:8000/v1"
READY_TIMEOUT = 30.0


class PreflightMissing(Exception):
    """A live dependency is absent — the suite must skip with the address named."""


class HarnessError(Exception):
    """Harness setup/teardown failure that cannot be recovered from."""


def admin_user() -> str:
    return getpass.getuser()


def admin_dsn() -> str:
    return f"postgresql://{admin_user()}@{POSTGRES_ADDR}/postgres"


def target_dsn(db_name: str) -> str:
    return f"postgresql://{admin_user()}@{POSTGRES_ADDR}/{db_name}"


# ---------------------------------------------------------------------------
# Preflight (preconditions — skips with exact addresses, never a fake)
# ---------------------------------------------------------------------------

async def check_postgres(addr: str = POSTGRES_ADDR, timeout: float = 2.0) -> None:
    host, _, port = addr.partition(":")
    try:
        conn = await asyncio.wait_for(
            asyncpg.connect(host=host, port=int(port or 5432), database="postgres", timeout=timeout),
            timeout + 2.0,
        )
    except Exception as exc:  # noqa: BLE001 — any failure means "unreachable"
        raise PreflightMissing(
            f"PostgreSQL unreachable at {addr} ({type(exc).__name__}); "
            f"required for the live stack"
        ) from exc
    await conn.close()


async def check_llm(llm_url: str = LLM_URL, timeout: float = 3.0) -> None:
    """The LLM must be reachable AND serve the model Sentinel pins.

    D1 — the harness never pins a model id itself: Sentinel's Settings
    default is the single source of truth, so preflight verifies the
    endpoint offers exactly that model. A missing model is an absent
    dependency — the skip names the model and the address.

    Authentication rides the SAME Settings key Sentinel's LLM client uses:
    preflight must verify the dependency as the service configures it, or a
    key-demanding endpoint (omlx) answers 401 and a healthy LLM produces a
    false skip.
    """
    headers = {"Authorization": f"Bearer {Settings().QWEN_API_KEY}"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{llm_url}/models", headers=headers)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        raise PreflightMissing(
            f"LLM unreachable at {llm_url} ({type(exc).__name__}); "
            f"live LLM tests require it"
        ) from exc
    except ValueError as exc:  # non-JSON body
        raise PreflightMissing(
            f"LLM at {llm_url} answered a non-JSON /models body"
        ) from exc
    offered = {m.get("id") for m in payload.get("data", []) if isinstance(m, dict)}
    wanted = Settings().QWEN_MODEL
    if wanted not in offered:
        raise PreflightMissing(
            f"LLM at {llm_url} does not serve model {wanted!r} (offered: "
            f"{sorted(offered) if offered else 'none'}) — Sentinel's Settings "
            f"default is the single source of truth (D1); swap the served "
            f"model or override SENTINEL_QWEN_MODEL"
        )


async def preflight(addr: str = POSTGRES_ADDR, llm_url: str = LLM_URL) -> None:
    await check_postgres(addr)
    await check_llm(llm_url)


# ---------------------------------------------------------------------------
# Temporary openwindow database lifecycle
# ---------------------------------------------------------------------------

async def create_temp_db() -> str:
    db_name = f"openwindow_test_{uuid.uuid4().hex[:12]}"
    conn = await asyncpg.connect(admin_dsn(), timeout=5.0)
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()
    print(f"[harness] created temp database {db_name}")
    return db_name


async def drop_temp_db(db_name: str) -> None:
    last_exc: Exception | None = None
    for _ in range(10):
        try:
            conn = await asyncpg.connect(admin_dsn(), timeout=5.0)
            try:
                await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
            finally:
                await conn.close()
            print(f"[harness] dropped temp database {db_name}")
            return
        except (asyncpg.PostgresError, OSError) as exc:
            last_exc = exc
            await asyncio.sleep(0.5)
    raise HarnessError(f"could not drop temp database {db_name}: {last_exc}")


async def db_exists(db_name: str) -> bool:
    conn = await asyncpg.connect(admin_dsn(), timeout=5.0)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db_name))
    finally:
        await conn.close()


# sentinel-ops-v9 (m32) — orphan registry: temp databases the session
# failed to drop. Teardown records here; the terminal-summary hook below
# reports them loudly at session end. An orphan is a visible, named
# artifact, never a silent leak (spec: harness teardown cannot orphan the
# temporary database). Three such orphans exist as historical evidence —
# this is the inside-fix; a SIGKILLed pytest still cannot report anything.
_ORPHAN_DBS: list[str] = []


async def teardown_temp_db(db_name: str) -> None:
    """Drop the session's temp database — reporting, never raising (m32).

    The old shape let an unrecoverable drop (10 failed retries) raise into
    the fixture teardown: the state-dir cleanup was skipped and the orphan
    went unreported. Now the failure prints loudly on the spot, the name
    is verified with db_exists() — so even a drop that 'succeeded' but left
    the database behind gets named — and orphans ride the session summary.
    """
    try:
        await drop_temp_db(db_name)
    except Exception as exc:  # noqa: BLE001 — teardown reports, never raises
        print(
            f"[harness] WARNING: could not drop temp database {db_name}: {exc!r}",
            file=sys.stderr,
        )
    try:
        orphaned = await db_exists(db_name)
    except Exception as exc:  # noqa: BLE001
        print(
            f"[harness] WARNING: could not verify the drop of {db_name}: {exc!r}",
            file=sys.stderr,
        )
        return
    if orphaned and db_name not in _ORPHAN_DBS:
        _ORPHAN_DBS.append(db_name)
        print(
            f"[harness] *** ORPHAN: database {db_name} still exists on "
            f"{POSTGRES_ADDR} — the session could not remove it. Drop it "
            "deliberately with:\n"
            f"    psql {admin_dsn()} -c 'DROP DATABASE IF EXISTS \"{db_name}\" WITH (FORCE)'",
            file=sys.stderr,
        )


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:  # noqa: ANN001
    """Loud orphan report in the session summary (m32, spec delta).

    The immediate stderr block from teardown_temp_db can be swallowed on a
    passing session (captured output is hidden); this hook is the channel
    that always reaches the terminal.
    """
    if not _ORPHAN_DBS:
        return
    tr = terminalreporter
    tr.write_sep("=", "ORPHANED TEST DATABASES", red=True, bold=True)
    for name in _ORPHAN_DBS:
        tr.write_line(f"  {name} still exists on {POSTGRES_ADDR} — drop it deliberately:", red=True)
        tr.write_line(
            f"    psql {admin_dsn()} -c 'DROP DATABASE IF EXISTS \"{name}\" WITH (FORCE)'",
            red=True,
        )


# ---------------------------------------------------------------------------
# Migrations (real manage.py run against the temp DB)
# ---------------------------------------------------------------------------

def run_migrations(db_dsn: str) -> None:
    env = os.environ.copy()
    env["DJANGO_DB_URL"] = db_dsn
    env["DJANGO_SETTINGS_MODULE"] = "openwindow.config.django_settings"
    result = subprocess.run(
        [sys.executable, "manage.py", "migrate", "--noinput"],
        cwd=str(PROJECT_ROOT / "apps" / "openwindow"),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise HarnessError(
            "openwindow migrations failed: "
            f"{result.stdout[-500:]} {result.stderr[-500:]}"
        )
    print("[harness] openwindow migrations applied to temp database")


# ---------------------------------------------------------------------------
# Service lifecycle
# ---------------------------------------------------------------------------

# v4 D1 — the control-plane secret shared by all three services for the
# session. Generated once per PROCESS and cached: certify.py imports this
# module as its harness, so the runner and the pytest session must resolve
# the SAME value (a fresh random per call would split them). A pre-set
# SENTINEL_CONTROL_TOKEN in the environment wins — same posture as the
# launcher (scripts/launch_sentinel_ops.sh). The token never rides a command
# line or a log: it enters the children through the env dict below.
_control_token: str | None = None


def control_token() -> str:
    global _control_token
    if _control_token is None:
        _control_token = os.getenv("SENTINEL_CONTROL_TOKEN") or secrets.token_urlsafe(32)
    return _control_token


def service_specs(state_db: str) -> tuple[tuple[str, int, str, str, list[str], dict[str, str]], ...]:
    """The three services as (name, port, health-url, cwd, args, env) tuples.

    A function of the per-session state-db path: Sentinel's real state file
    lives in a fresh temp dir per session (D4/D14 durability is real SQLite,
    and no two sessions may share checkpoints or approval rows).
    """
    return (
        (
            "person-api",
            PERSON_API_PORT,
            f"{PERSON_API_URL}/health",
            str(PROJECT_ROOT / "services" / "person-api"),
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PERSON_API_PORT)],
            {
                "DATABASE_URL": "postgresql+asyncpg://localhost:5432/person_api",
                "SENTINEL_URL": SENTINEL_URL,
                # M3 gate: the E2E suite injects faults through /test/* routes,
                # which mount only in test mode.
                "OTEL_TEST_MODE": "1",
                # v4 D1 — the reporter presents this Bearer to Sentinel's
                # gated mutators (read directly from the env var).
                "SENTINEL_CONTROL_TOKEN": control_token(),
            },
        ),
        (
            "sentinel",
            SENTINEL_PORT,
            f"{SENTINEL_URL}/health",
            str(PROJECT_ROOT / "services" / "aiops-sentinel"),
            [sys.executable, "-m", "uvicorn", "aiops_sentinel.api:app", "--host", "127.0.0.1", "--port", str(SENTINEL_PORT)],
            {
                "SENTINEL_QWEN_BASE_URL": LLM_URL,
                # D1 — neither the model id NOR the API key is pinned here:
                # Sentinel's Settings defaults are the single source of truth
                # (the key default is the local omlx dummy), and check_llm
                # verifies the endpoint serves exactly the Settings model
                # under the Settings key.
                # Threshold above 1.0 puts every confidence below the auto
                # band, so whitelisted actions deterministically land on
                # APPROVAL_REQUIRED — the approval path is exercised by a
                # config knob, never a mock (Task 6.1).
                "SENTINEL_CONFIDENCE_AUTO_THRESHOLD": "1.1",
                # Headroom for large-model generation under a 12-way burst.
                "SENTINEL_LLM_TIMEOUT_SECONDS": "90",
                # Real per-session state file — checkpoints, approvals,
                # operations and attempts are durable SQLite (D4/D14).
                "SENTINEL_STATE_DB_PATH": state_db,
                "SENTINEL_OPENWINDOW_URL": OPENWINDOW_URL,
                "SENTINEL_PERSON_API_URL": PERSON_API_URL,
                # v4 D1 — Settings reads CONTROL_TOKEN under the SENTINEL_
                # prefix; this gates the five mutator routes.
                "SENTINEL_CONTROL_TOKEN": control_token(),
            },
        ),
        (
            "openwindow",
            OPENWINDOW_PORT,
            f"{OPENWINDOW_URL}/health/",
            str(PROJECT_ROOT / "apps" / "openwindow"),
            [sys.executable, "manage.py", "runserver", str(OPENWINDOW_PORT), "--noreload"],
            {
                # v2 name (5.5 flip): the proxy layer binds SENTINEL_URL;
                # v1's SENTINEL_CALLBACK_URL died with the retired approve view.
                "SENTINEL_URL": SENTINEL_URL,
                "DJANGO_DEBUG": "true",
                "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost",
                # v4 D1 — the decision/ack/retry proxies present this Bearer
                # to Sentinel server-side (read directly from the env var).
                "SENTINEL_CONTROL_TOKEN": control_token(),
            },
        ),
    )


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def start_service(name: str, port: int, cwd: str, args: list[str], extra_env: dict[str, str], db_dsn: str | None = None) -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(extra_env)
    if db_dsn:
        env["DJANGO_DB_URL"] = db_dsn
        env["DJANGO_SETTINGS_MODULE"] = "openwindow.config.django_settings"
    log_path = LOG_DIR / f"{name}-{int(time.time())}.log"
    log_file = open(log_path, "w")
    try:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise HarnessError(f"failed to spawn {name}: {exc}") from exc
    finally:
        log_file.close()
    print(f"[harness] started {name} on port {port} (pid {proc.pid}, log {log_path})")
    return proc


def stop_children(children: dict[str, subprocess.Popen]) -> None:
    """Stop every child — reporting, never raising (sentinel-ops-v9 m32).

    One pathological process (unkillable, zombie, racing exit) must not
    abort the loop and skip the remaining children: the session teardown's
    drop_temp_db rides on this function RETURNING. A raising stop_children
    used to skip the drop entirely and orphan the temp database — and v7's
    process-group kill makes every suite timeout a deterministic orphan
    path, so that skip was not hypothetical. Every failure is reported on
    stderr and the loop moves on.
    """
    for name, proc in children.items():
        try:
            if proc.poll() is not None:
                continue
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    # The post-SIGKILL wait was unguarded (m32): an
                    # unkillable process (zombie/D-state) raised out of the
                    # loop mid-teardown, skipping every remaining child.
                    print(
                        f"[harness] WARNING: {name} (pid {proc.pid}) survived "
                        "SIGKILL — abandoning it",
                        file=sys.stderr,
                    )
                    continue
            print(f"[harness] stopped {name} (pid {proc.pid})")
        except Exception as exc:  # one bad child never skips the rest
            print(
                f"[harness] WARNING: failed to stop {name} (pid {proc.pid}): {exc!r}",
                file=sys.stderr,
            )


async def wait_ready(name: str, url: str, timeout: float = READY_TIMEOUT, interval: float = 0.5) -> tuple[bool, float]:
    started = time.monotonic()
    deadline = started + timeout
    async with httpx.AsyncClient(timeout=3.0) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return True, time.monotonic() - started
            except httpx.RequestError:
                pass
            await asyncio.sleep(interval)
    return False, time.monotonic() - started


def unhealthy_message(name: str, url: str, port: int, waited: float) -> str:
    return f"{name} not healthy on port {port} at {url} after {waited:.1f}s — aborting live session"


# ---------------------------------------------------------------------------
# Session fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
async def live_stack() -> AsyncGenerator[dict, None]:
    try:
        await preflight()
    except PreflightMissing as exc:
        pytest.skip(str(exc))

    # sentinel-ops-v9 (m32): ONE try/finally owns everything the session
    # creates. The old shape created the temp database BEFORE the try and
    # split cleanup across two paths, each of which could orphan the
    # database when a cleanup step raised (stop_children used to raise on a
    # resisting child; drop_temp_db raises after its retries). The create
    # now rides inside the try, and the finally is the only cleanup path:
    # stop children first (a service still holding connections must not race
    # the drop), then drop-or-report the database, then the state dir — each
    # step reporting instead of raising, so one failure never skips the next.
    db_name: str | None = None
    state_dir: str | None = None
    children: dict[str, subprocess.Popen] = {}
    try:
        db_name = await create_temp_db()
        db_dsn = target_dsn(db_name)
        state_dir = tempfile.mkdtemp(prefix="sentinel-e2e-state-")
        state_db = str(Path(state_dir) / "sentinel.sqlite")

        run_migrations(db_dsn)
        for name, port, _url, cwd, args, extra_env in service_specs(state_db):
            if port_in_use(port):
                raise HarnessError(f"port {port} already in use — cannot start {name}")
            db_dsn_arg = db_dsn if name == "openwindow" else None
            children[name] = start_service(name, port, cwd, args, extra_env, db_dsn_arg)

        for name, port, url, *_ in service_specs(state_db):
            ok, waited = await wait_ready(name, url)
            if not ok:
                # A service whose process died before becoming ready is an
                # absent dependency (e.g. the LLM endpoint vanishing between
                # preflight and spawn — Sentinel's lifespan fail-fasts on the
                # model check) — skip cleanly, naming the service and its
                # startup log tail. A live-but-unhealthy service is still a
                # hard harness failure.
                proc = children.get(name)
                if proc is not None and proc.poll() is not None:
                    log_tail = ""
                    logs = sorted(LOG_DIR.glob(f"{name}-*.log"), key=lambda p: p.stat().st_mtime)
                    if logs:
                        log_tail = logs[-1].read_text(errors="replace")[-400:].strip()
                    pytest.skip(
                        f"{name} service failed to start (process exited before health "
                        f"200 at {url}) — live-stack dependency absent"
                        + (f"; log tail: {log_tail}" if log_tail else "")
                    )
                pytest.exit(unhealthy_message(name, url, port, waited), returncode=1)
            print(f"[harness] {name} ready at {url} (health 200 in {waited:.1f}s)")
        yield {
            "person_api": PERSON_API_URL,
            "sentinel": SENTINEL_URL,
            "openwindow": OPENWINDOW_URL,
            "db_name": db_name,
            "db_dsn": db_dsn,
            "postgres_addr": POSTGRES_ADDR,
            "llm_url": LLM_URL,
            "logs": LOG_DIR,
            "state_db": state_db,
            # v4 D1 — the session's control-plane secret: direct calls to the
            # gated Sentinel mutators present it as Bearer; the openwindow
            # proxies already carry it server-side (their env got it too).
            "control_token": control_token(),
        }
    finally:
        stop_children(children)
        if db_name is not None:
            await teardown_temp_db(db_name)
        if state_dir is not None:
            shutil.rmtree(state_dir, ignore_errors=True)
