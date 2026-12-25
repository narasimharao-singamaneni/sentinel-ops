"""Runner unit tests (v7/M7): the per-suite timeout is ENFORCEABLE.

The regression these pin: the old runner read the child's stdout with a
blocking read-til-EOF loop before its only ``wait(timeout=...)`` — a hung
child holding stdout open blocked forever, and the TimeoutExpired handler
reported without killing, leaving orphans that poisoned the next suite's
port guard. These tests spawn a child that prints a line, binds a port,
then hangs with stdout open under a short budget, and assert:

  1. the verdict is TIMEOUT within (budget + bounded grace), not forever;
  2. the child's process is dead — nothing survives holding its port;
  3. normal suites' PASS/FAIL/SKIP verdicts and summary parsing are
     unchanged.

Run from the repo root: ``uv run pytest scripts/test_run_all_tests.py -v``
"""

import os
import socket
import subprocess
import time

import pytest

import run_all_tests
from run_all_tests import run_suite


@pytest.fixture(scope="module", autouse=True)
def _warm_uv():
    """One throwaway ``uv run`` so environment resolution never eats a
    test's timeout budget (the child must start and hang WITHIN it)."""
    result = subprocess.run(
        ["uv", "run", "python", "-c", "print('warm')"],
        cwd=str(run_all_tests.PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def _wait_for(predicate, deadline_s: float):
    """Poll ``predicate()`` until true or the deadline passes; returns
    the last truthy/falsy value."""
    end = time.time() + deadline_s
    value = predicate()
    while not value and time.time() < end:
        time.sleep(0.1)
        value = predicate()
    return value


def test_hung_child_times_out_within_budget_and_group_dies(tmp_path):
    """+v: a child that prints a line, binds a port, then hangs with
    stdout open is reported TIMEOUT within its budget, and no child
    survives holding the port (the port-guard cascade M7 describes)."""
    pid_file = tmp_path / "child.pid"
    port_file = tmp_path / "child.port"
    child = (
        "import os, socket, time\n"
        "print('child: first line', flush=True)\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.bind(('127.0.0.1', 0))\n"
        "sock.listen(1)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"open({str(port_file)!r}, 'w').write(str(sock.getsockname()[1]))\n"
        "time.sleep(300)\n"
    )
    budget = 4
    suite = {
        "name": "hang-probe",
        "cwd": ".",
        "description": "synthetic hung child (v7 M7 test)",
        "args": ["python", "-c", child],
        "timeout": budget,
    }

    wall_start = time.time()
    verdict = run_suite(suite)
    wall = time.time() - wall_start

    # TIMEOUT within budget + bounded grace — the old code blocked forever.
    assert verdict["status"] == "TIMEOUT"
    assert verdict["summary"] == f"Suite timed out after {budget}s"
    assert verdict["returncode"] == -1  # existing verdict shape unchanged
    assert wall < budget + run_all_tests.READER_JOIN_GRACE + 5

    # The child started inside the budget and recorded its pid + port
    # before hanging; both files exist by verdict time.
    assert _wait_for(pid_file.exists, 5), "child never started (no pid file)"
    assert _wait_for(port_file.exists, 5), "child never started (no port file)"
    pid = int(pid_file.read_text())
    port = int(port_file.read_text())

    # No survivor: the child process is gone...
    dead = _wait_for(
        lambda: _pid_gone(pid), 10
    )
    assert dead, f"child {pid} survived the process-group kill"

    # ...and nothing holds the port it bound: the bind below raises
    # OSError (EADDRINUSE) if a survivor still listens on it.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))  # must succeed — port is free


def _pid_gone(pid: int) -> bool:
    """True when the pid no longer exists (zombies excluded: a zombie
    still answers signal 0 but holds no fds — wait it out briefly)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # Still answerable: if it's a zombie it holds no socket; give the
    # reaper a moment, then treat fd-holding survival as failure by
    # checking the port instead (the bind below is the hard assertion).
    try:
        with open(f"/proc/{pid}/status") as fh:  # Linux only; macOS: absent
            if "State:\tZ" in fh.read():
                return True
    except OSError:
        pass
    return False


def test_pass_verdict_and_summary_parsing_unchanged():
    """A child that exits 0 with a pytest summary line: PASS, returncode
    0, summary parsed from the line (the verdict shape is unchanged)."""
    suite = {
        "name": "fake-pass",
        "cwd": ".",
        "description": "synthetic passing child (verdict shape)",
        "args": ["python", "-c", "print('======= 3 passed in 0.01s =======')"],
        "timeout": 60,
    }
    verdict = run_suite(suite)
    assert verdict["status"] == "PASS"
    assert verdict["returncode"] == 0
    assert "3 passed" in verdict["summary"]


def test_fail_verdict_unchanged():
    """A child that exits non-zero: FAIL with its real returncode."""
    suite = {
        "name": "fake-fail",
        "cwd": ".",
        "description": "synthetic failing child (verdict shape)",
        "args": [
            "python",
            "-c",
            "print('======= 1 failed in 0.01s ======='); raise SystemExit(1)",
        ],
        "timeout": 60,
    }
    verdict = run_suite(suite)
    assert verdict["status"] == "FAIL"
    assert verdict["returncode"] == 1


def test_skip_verdict_unchanged():
    """Exit 0 with only skips: SKIP (pass-or-skip CI semantics intact)."""
    suite = {
        "name": "fake-skip",
        "cwd": ".",
        "description": "synthetic skip-only child (verdict shape)",
        "args": ["python", "-c", "print('======= 5 skipped in 0.01s =======')"],
        "timeout": 60,
    }
    verdict = run_suite(suite)
    assert verdict["status"] == "SKIP"
    assert verdict["returncode"] == 0


def test_absent_tests_dir_still_skips_cleanly():
    """The tests_path tolerance is untouched by the timeout rewrite."""
    suite = {
        "name": "absent-suite",
        "cwd": ".",
        "description": "absent tests dir (skip tolerance)",
        "tests_path": "no_such_tests_dir_v7",
        "args": ["pytest"],
        "timeout": 60,
    }
    verdict = run_suite(suite)
    assert verdict["status"] == "SKIP"
    assert "absent" in verdict["summary"]