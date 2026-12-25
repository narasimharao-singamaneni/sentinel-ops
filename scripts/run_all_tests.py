#!/usr/bin/env python3
"""
Master integration test script for sentinel-ops monorepo.

Executes pytest across all 5 test suites (the v2 list; every test file
under services/, apps/, chaos/ and integration/ is reachable — each suite
runs pytest discovery over its own tests/ dir, so no suite is
double-registered and none is orphaned):
  1. services/person-api/ — FastAPI endpoint & telemetry tests
  2. services/aiops-sentinel/ — AI Ops engine: test_graph, test_hitl,
     test_rag, test_policy, test_operations, test_api_contract,
     test_tools_mcp + the unit suites (state, store, tools_read,
     tools_registry, tools_execute, tools_reconcile, tools_prepare)
  3. apps/openwindow/ — Django dashboard (approval queue, reconciliation,
     decision/execution history), ingestion, models
  4. chaos/ — Python chaos harness (6 failure scenarios)
  5. integration/ — No-mock live E2E at its 900s timeout (spawns real
     services; skips cleanly when the real LLM or PostgreSQL is absent)

Usage:
    uv run python scripts/run_all_tests.py

Pre-flight sync:
    Automatically runs `uv sync --all-packages` to ensure all member
    dependencies are installed in the shared .venv before executing tests.

Timeout enforcement (v7/M7): each suite child is spawned in its own
session (start_new_session=True) and its output is read on a worker
thread under a deadline join, so the per-suite budget bounds the WHOLE
child run — not a post-EOF wait a hung child can defer forever. On
expiry the runner kills the child's entire process group (os.killpg)
and reaps it: no orphaned pytest survives holding ports 8001-8003 to
poison the next suite's port guard.

Signal traps (v10/M4): INT/TERM to the runner cascade the group kill
over the currently running suite (_CURRENT_PROC, tracked around each
Popen) and exit non-zero — the suites run in their own sessions, so an
external kill over the runner's group would otherwise orphan the live
suite. Remaining suites are skipped (SystemExit rides past the loop's
except-Exception).
"""

import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Bounded grace for pipe teardown / reaping after a kill: the dead
# child's stdout EOF unblocks the reader thread on its own; the grace
# only bounds the residual teardown so the runner itself never hangs.
READER_JOIN_GRACE = 2.0

SUITES = [
    {
        "name": "person-api",
        "cwd": "services/person-api",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 120,
        "description": "FastAPI endpoint & telemetry tests",
    },
    {
        "name": "aiops-sentinel",
        "cwd": "services/aiops-sentinel",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "tests_path": "tests",
        "timeout": 120,
        "description": (
            "AI Ops engine — graph, HITL, RAG, policy, operations, "
            "API contract, MCP tools + unit suites"
        ),
    },
    {
        "name": "openwindow",
        "cwd": "apps/openwindow",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 120,
        "description": (
            "Django dashboard (approval queue, reconciliation, history), "
            "ingestion, models"
        ),
    },
    {
        "name": "chaos",
        "cwd": "chaos",
        "args": ["pytest", "test_chaos_harness.py", "-v", "--tb=short"],
        "timeout": 600,
        "description": "Chaos harness — 6 failure scenarios",
    },
    {
        "name": "integration",
        "cwd": "integration",
        "args": ["pytest", "tests/", "-v", "--tb=short"],
        "timeout": 900,
        "description": "No-mock live E2E — requires real LLM + Postgres (skips cleanly when absent)",
    },
]


def _parse_pytest_summary(line: str) -> tuple:
    """Extract (passed, skipped, failed) counts from pytest's final summary line."""

    def field(word: str) -> int:
        match = re.search(rf"(\d+)\s+{word}\b", line)
        return int(match.group(1)) if match else 0

    return field("passed"), field("skipped"), field("failed")


def ensure_sync():
    """Run uv sync --all-packages to install all member deps into .venv."""
    print("\nPre-flight: syncing workspace dependencies...")
    result = subprocess.run(
        ["uv", "sync", "--all-packages"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode == 0:
        print("  Dependencies synced successfully.")
    else:
        print(f"  WARNING: sync returned {result.returncode}")
        print(f"  stderr: {result.stderr[:500]}")


def _read_child_output(stream, holder: dict) -> None:
    """Worker thread: stream the child's merged stdout/stderr line by line
    (the runner's live echo, preserved from the old blocking loop) and
    remember the last pytest summary line. Ends at the child's EOF —
    which the process-group kill guarantees once the child is dead."""
    for line in stream:
        print(line.rstrip())
        if any(kw in line for kw in ("passed", "skipped", "failed", "error")):
            holder["summary"] = line.strip()


def _kill_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL the child's ENTIRE process group (its own session, thanks
    to start_new_session=True): the pytest parent AND everything it
    spawned — harness subprocesses, xdist workers. POSIX-only killpg is
    fine: the repo's targets are macOS/Linux dev and CI. Best-effort —
    the child may have exited in the race between join-expiry and here."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


# M4 (sentinel-ops-v10 D4): the currently running suite child. Tracked so
# a signal to the RUNNER cascades the group kill over the live suite
# instead of orphaning it: the suite runs in its OWN session (the runner
# spawns it with start_new_session=True), so an external killpg over the
# runner's group never reaches a running suite — the cascade has to
# originate here.
_CURRENT_PROC: subprocess.Popen | None = None


def _on_signal(signum, _frame) -> None:
    """INT/TERM to the runner: kill the running suite's whole process
    group, then exit non-zero. Runs in the main thread (Python delivers
    signals there); SystemExit skips the remaining suites — it is a
    BaseException, so the suite loop's ``except Exception`` cannot
    swallow it."""
    if _CURRENT_PROC is not None and _CURRENT_PROC.poll() is None:
        _kill_process_group(_CURRENT_PROC)
    raise SystemExit(128 + signum)


def _reap(proc: subprocess.Popen) -> None:
    """Reap the child after the group kill, bounded; escalate to a direct
    kill so the runner itself can never hang (SIGKILL cannot be ignored
    on the target platforms — this is belt-and-braces)."""
    try:
        proc.wait(timeout=READER_JOIN_GRACE)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_suite(suite: dict) -> dict:
    """Run a single test suite using uv run from its workspace directory.

    Streams output in real-time for visibility.
    """
    name = suite["name"]
    cwd = suite["cwd"]
    args = suite["args"]
    timeout = suite.get("timeout", 300)

    # Tolerance: a suite whose tests directory is absent skips cleanly
    # instead of failing the run. Every v2 suite is present today — this
    # is defense against a broken/partial checkout, not migration scaffolding.
    tests_path = suite.get("tests_path")
    if tests_path and not (PROJECT_ROOT / cwd / tests_path).exists():
        print(f"\n{'=' * 70}")
        print(f"  {name}: {suite['description']}")
        print(f"{'=' * 70}")
        print(f"{name}: {cwd}/{tests_path}/ absent — skipping "
              f"(no tests directory to run)")
        return {
            "name": name,
            "status": "SKIP",
            "returncode": 0,
            "elapsed": 0.0,
            "summary": f"{tests_path}/ absent — suite not present",
        }

    print(f"\n{'=' * 70}")
    print(f"  {name}: {suite['description']}")
    print(f"  Working directory: {cwd}")
    print(f"  Timeout: {timeout}s")
    print(f"{'=' * 70}")

    start = time.time()
    cmd = ["uv", "run"] + args
    cwd_path = PROJECT_ROOT / cwd

    global _CURRENT_PROC
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # Own session/process group: killpg below reaches the whole tree
        # and can never touch the runner's own group.
        start_new_session=True,
    )
    # M4 (sentinel-ops-v10 D4): the signal handler cascades the group
    # kill over THIS child if the runner is signalled mid-suite; the
    # finally clears the tracking on every exit path (return included).
    _CURRENT_PROC = proc
    try:
        holder = {"summary": ""}
        reader = threading.Thread(
            target=_read_child_output, args=(proc.stdout, holder), daemon=True
        )
        reader.start()
        # Deadline-bound join: the budget applies to the WHOLE child run.
        # The old blocking read-til-EOF only ended at EOF and deferred the
        # timeout past the child's lifetime — a hung pytest holding stdout
        # open blocked here forever.
        reader.join(timeout)

        if reader.is_alive():
            # Budget exceeded: kill the whole process group so no orphaned
            # pytest survives holding ports 8001-8003 for the next suite's
            # port-availability guard, then bound the pipe teardown and reap.
            elapsed = time.time() - start
            print(f"\nTimeout after {elapsed:.1f}s — killing process group")
            _kill_process_group(proc)
            reader.join(READER_JOIN_GRACE)  # the dead child's EOF unblocks it
            _reap(proc)
            return {
                "name": name,
                "status": "TIMEOUT",
                "returncode": -1,
                "elapsed": elapsed,
                "summary": f"Suite timed out after {timeout}s",
            }

        # Output reached EOF; reap the child. If it lingers anyway (stdout
        # closed but the process still alive), kill its group too — the
        # runner never leaves a survivor behind.
        try:
            proc.wait(timeout=READER_JOIN_GRACE)
        except subprocess.TimeoutExpired:
            print("\nChild lingered after closing stdout — killing process group")
            _kill_process_group(proc)
            _reap(proc)

        elapsed = time.time() - start
        summary_line = holder["summary"] or f"Exit code: {proc.returncode}"

        passed, skipped, _failed = _parse_pytest_summary(summary_line)
        if proc.returncode != 0:
            status = "FAIL"
        elif passed == 0 and skipped > 0:
            status = "SKIP"
        else:
            status = "PASS"
        print(f"Duration: {elapsed:.1f}s | Status: {status} (passed {passed}, skipped {skipped})")

        return {
            "name": name,
            "status": status,
            "returncode": proc.returncode,
            "elapsed": elapsed,
            "summary": summary_line,
        }
    finally:
        _CURRENT_PROC = None


def main():
    # M4 (sentinel-ops-v10 D4): trap INT/TERM around the whole run — a
    # signalled runner cascades the group kill over whatever suite is
    # live (each suite runs in its own session, so nothing else reaches
    # it) and exits non-zero, skipping the remaining suites.
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    print("Sentinel-Ops Monorepo Test Runner")
    print(f"Project root: {PROJECT_ROOT}")
    print(f"Python: {sys.version}")
    print(f"Suites: {len(SUITES)}")

    # Pre-flight: ensure all member deps are in .venv
    ensure_sync()

    results = []
    total_start = time.time()

    for suite in SUITES:
        try:
            res = run_suite(suite)
            results.append(res)
        except Exception as e:
            results.append({
                "name": suite["name"],
                "status": "ERROR",
                "returncode": -1,
                "elapsed": 0.0,
                "summary": str(e),
            })

    total_elapsed = time.time() - total_start

    # Final summary
    passed = sum(1 for r in results if r["status"] == "PASS")
    skipped = sum(1 for r in results if r["status"] == "SKIP")
    failed = sum(1 for r in results if r["status"] not in ("PASS", "SKIP"))

    print(f"\n{'=' * 70}")
    print(f"  FINAL SUMMARY")
    print(f"{'=' * 70}")
    for r in results:
        icon = {"PASS": "\u2705", "SKIP": "\u27a1"}.get(r["status"], "\u274c")
        print(f"  {icon} {r['name']}: {r['summary']} ({r['elapsed']:.1f}s")

    total_line = f"{passed}/{len(SUITES)} suites passed"
    if skipped:
        total_line += f", {skipped} skipped"
    if failed:
        total_line += f", {failed} failed"
    print(f"\nTotal: {total_line} in {total_elapsed:.1f}s")

    if failed:
        print(f"\n{failed} suite(s) failed. See output above for details.")
        sys.exit(1)
    elif skipped:
        print("\nCompleted — some suites skipped (external dependencies absent; see preflight messages).")
        sys.exit(0)
    else:
        print("\nAll suites passed!")
        sys.exit(0)


if __name__ == "__main__":
    main()
