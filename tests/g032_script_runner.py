"""Run a tests/integration/g032_*.py script inside pytest, against the local APUQ checkout at APU's pin.

A script no runner collects is not a test (lesson 2026-11-17, #88): FULL runs each deterministic integration
script through a wrapper built on this helper. Without a local APUQ checkout holding the pinned commit the wrapper
skips loudly, naming the script; under CI it fails instead. Each script stops only its own unreaped children.
The helper starts the script as the leader of a new process group and signals only that group, only on a timeout,
and only while the script is still unreaped (its pid, and so the group id, cannot be reused yet): the script's
servers and workers end with it instead of being orphaned. Then the helper reaps the script.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "tests" / "integration"
PIN = re.compile(r"apuq\[http\] @ git\+https://github\.com/GenBrainAI/apuq\.git@([0-9a-f]{40})")

# Every g032 script runs real `apu work` cores: without os.waitid (macOS before Python 3.13) they refuse at start
# (tests/test_work_darwin_needs_waitid.py), so no script can pass there.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")


def pinned_apuq():
    return PIN.search((ROOT / "pyproject.toml").read_text()).group(1)


def not_run(message):
    if os.environ.get("CI"):
        pytest.fail(message)
    pytest.skip(message)


def apuq_checkout(pinned, script):
    for path in filter(None, [os.environ.get("APUQ_SRC"), str(ROOT.parent / "apuq")]):
        done = subprocess.run(["git", "-C", path, "cat-file", "-e", f"{pinned}^{{commit}}"],
                              capture_output=True, text=True, timeout=60)
        if done.returncode == 0:
            return path
    not_run(f"no local APUQ checkout containing the pin {pinned[:12]} (set APUQ_SRC); {script} NOT run")


def run_script(script, *extra, timeout):
    """Run the script with the pinned APUQ; return its last stdout line as JSON (the script's summary)."""
    pinned = pinned_apuq()
    source = apuq_checkout(pinned, script)
    # The script's own traceback goes to the test's captured stderr; the assertion message stays constant.
    returncode, stdout = run_held_group([sys.executable, str(INTEGRATION / script), "--apuq-source", source,
                                         "--apuq-head", pinned, *extra], cwd=INTEGRATION, timeout=timeout)
    diagnostic_ok = bool(returncode is not None)
    assert diagnostic_ok, f"{script} timed out after {timeout}s; its process group was killed and reaped"
    diagnostic_ok = bool(returncode == 0)
    assert diagnostic_ok, f"{script} failed; its traceback is in the captured stderr above"
    lines = stdout.strip().splitlines()
    diagnostic_ok = bool(lines)
    assert diagnostic_ok, f"{script} exited 0 but printed no summary"
    return pinned, json.loads(lines[-1])


TERM_GRACE_SECONDS = 20
KILLED_READ_SECONDS = 30


def _running(pid):
    """Observation only, no signal and no reap: absent, or a zombie, is not running."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=30).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def _signal_group(proc, sig):
    """Signal the group of a held, unreaped leader (so the id is pinned). macOS refuses a group of zombies only."""
    try:
        os.killpg(proc.pid, sig)  # signal-owner: run_held_group's own Popen, checked unreaped by the caller
    except (ProcessLookupError, PermissionError):
        pass


def run_held_group(argv, *, cwd, timeout):
    """Run argv as a new process group's leader; return (returncode, stdout), or (None, stdout) after a timeout.

    On a timeout or any other exit from the first wait (an interrupt included, CSO delta N1 on apu #92), while the
    leader is unreaped (its returncode unset: alive, or a zombie that still pins the group id), the group gets
    SIGTERM, so the script's own cleanup can stop what it started in other sessions (g032_crash.py starts its server
    and workers with start_new_session; secrev triage item 8). Once the leader stops running, or after
    TERM_GRACE_SECONDS, or if the wait itself fails, the group gets SIGKILL, and only then is the leader reaped.
    Waiting for it is done with ps, never with poll(): poll() is itself a reap, and a reaped leader's group id may be
    reused, so it would never be signalled again. A leader already reaped is never signalled.
    """
    # Only the sweep loads this plugin. Ordinary script runs keep their argv and
    # environment unchanged; no sitecustomize is inherited by product children.
    plugin = sys.modules.get("env_render_sweep_plugin")
    if os.environ.get("APU_SWEEP_MODE") and plugin is not None:
        argv = plugin.script_argv(argv, INTEGRATION)
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, text=True, start_new_session=True)  # launch: runs the g032 script argv its callers in this module build
    ended = False
    try:
        stdout, _ = proc.communicate(timeout=timeout)
        ended = True
        return proc.returncode, stdout
    except subprocess.TimeoutExpired:
        if proc.returncode is not None:
            # Reaped already: its group id may be reused, so nothing is signalled, and a stray member may hold
            # stdout open, so it is not read either.
            proc.stdout.close()
            return None, ""
    finally:
        # Any exit from the first wait but a normal end: the timeout, an interrupt or any other error (CSO delta N1
        # on apu #92). The same TERM, grace and KILL run for each, so the script's own cleanup gets its chance.
        if not ended:
            _stop_group(proc)
    try:
        stdout, _ = proc.communicate(timeout=KILLED_READ_SECONDS)
    except subprocess.TimeoutExpired:
        # A process outside the killed group still holds stdout open: stop reading, and reap the killed leader.
        proc.stdout.close()
        proc.wait(timeout=KILLED_READ_SECONDS)
        stdout = ""
    return None, stdout


def _stop_group(proc):
    """SIGTERM the held group, wait up to TERM_GRACE_SECONDS for the leader with ps, then SIGKILL it.

    A leader already reaped (returncode set) is never signalled: its group id may be reused.
    """
    if proc.returncode is not None:
        return
    _signal_group(proc, signal.SIGTERM)
    try:
        deadline = time.monotonic() + TERM_GRACE_SECONDS
        while time.monotonic() < deadline and _running(proc.pid):
            time.sleep(0.1)
    finally:
        # An interrupt, a ps timeout or an OSError in the wait must not skip the SIGKILL (CSO-CHANGES B1 on
        # apu #92): the leader is still unreaped here, so its group id is still pinned.
        if proc.returncode is None:
            _signal_group(proc, signal.SIGKILL)
