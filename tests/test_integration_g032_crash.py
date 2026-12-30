"""The real crash/reclaim integration script runs inside pytest, so FULL catches it (escaped defect from #86).

tests/integration/g032_crash.py starts a real APUQ queue over HTTP and real `apu work` cores with a deterministic
fake harness. pytest never collected it, so when #86 moved the harness into the goal supervisor's own group (killed
with the worker), the script's stale expectation (the orphaned harness exits only when asked) failed 3 of 3 runs on
main and no FULL saw it. It needs a local APUQ checkout holding APU's pinned commit: skipped loudly without one, and
a failure under CI.
"""
import os
import re
import subprocess
import sys
import threading
import time

from g032_script_runner import INTEGRATION, apuq_checkout, needs_waitid, pinned_apuq, run_held_group, run_script

# The script's private temp dir as it appears in its children's argv: tempfile's prefix, 8 name characters, a '/'.
# A bare 'g032-crash-' would also match any shell whose command text names it.
RUN_DIR = re.compile(r"/g032-crash-[A-Za-z0-9_]{8}/")
TIMEOUT_AFTER_LAUNCH = 8  # seconds: after the script's server and first workers start, well before it ends


@needs_waitid
def test_the_crash_reclaim_integration_script_passes():
    pinned, summary = run_script("g032_crash.py", timeout=240)
    assert summary["result"] == "pass" and summary["apuq_head"] == pinned
    assert summary["harness_ended_with_worker"] is True


def crash_pids():
    """Live processes the crash script started: their argv names its private temp dir (g032-crash-...). ps only."""
    ps = subprocess.run(["ps", "-ww", "-eo", "pid=,stat=,args="], capture_output=True, text=True, timeout=30)
    diagnostic_ok = bool(ps.returncode == 0 and ps.stdout.strip())
    assert diagnostic_ok, "ps gave no process list"
    rows = [line.split(None, 2) for line in ps.stdout.splitlines()]
    return {int(row[0]) for row in rows if len(row) == 3 and not row[1].startswith("Z") and RUN_DIR.search(row[2])}


@needs_waitid
def test_a_timed_out_crash_script_leaves_none_of_its_processes():
    """secrev triage item 8: g032_crash.py starts its server and workers in their own sessions, which the runner's
    group kill cannot reach. A timeout must still leave none of them running (the script stops them on SIGTERM)."""
    pinned = pinned_apuq()
    source = apuq_checkout(pinned, "g032_crash.py")
    diagnostic_ok = bool(not crash_pids())
    assert diagnostic_ok, "processes of an earlier crash run are still alive; this test cannot judge its own"
    seen, done = set(), threading.Event()

    def watch():
        while not done.is_set():
            seen.update(crash_pids())
            time.sleep(0.2)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        returncode, _ = run_held_group([sys.executable, str(INTEGRATION / "g032_crash.py"), "--apuq-source", source,
                                        "--apuq-head", pinned], cwd=INTEGRATION, timeout=TIMEOUT_AFTER_LAUNCH)
    finally:
        done.set()
        watcher.join()
    diagnostic_ok = bool(returncode is None)
    assert diagnostic_ok, "the crash script finished before the timeout; raise nothing, lower TIMEOUT_AFTER_LAUNCH"
    diagnostic_ok = bool(seen)
    assert diagnostic_ok, "no server or worker was running before the timeout, so the test proves nothing"
    deadline = time.monotonic() + 15
    while crash_pids() and time.monotonic() < deadline:
        time.sleep(0.2)
    left = crash_pids()
    if left:
        print(f"stray crash-run pid(s) {sorted(left)} left running; not signalled by the test")
    diagnostic_ok = bool(not left)
    assert diagnostic_ok, "a server or worker of the timed-out crash script outlived it (pids printed above)"


@needs_waitid
def test_a_sigkilled_crash_script_leaves_none_of_its_processes(tmp_path):
    """11-18 residual on apu #92: SIGKILL runs no cleanup, so g032_crash.py's own-session server and workers must
    end without it. Each is started through a lifeline shim that holds it and stops it when the script's pipe hits
    EOF. The test SIGKILLs only the script it started itself, and only observes the rest with ps."""
    pinned = pinned_apuq()
    source = apuq_checkout(pinned, "g032_crash.py")
    diagnostic_ok = bool(not crash_pids())
    assert diagnostic_ok, "processes of an earlier crash run are still alive; this test cannot judge its own"
    script = subprocess.Popen([sys.executable, str(INTEGRATION / "g032_crash.py"), "--apuq-source", source,
                               "--apuq-head", pinned], cwd=INTEGRATION, env={**os.environ, "TMPDIR": str(tmp_path)},
                              stdout=subprocess.DEVNULL, start_new_session=True)
    try:
        # Wait for the first worker's harness marker, so a worker (not only the server or the clone) is running
        # when the script dies (CSO NIT 3 on 86494673).
        deadline = time.monotonic() + 90
        while (not list(tmp_path.glob("g032-crash-*/1.started")) and script.poll() is None
               and time.monotonic() < deadline):
            time.sleep(0.1)
        seen = crash_pids()
        diagnostic_ok = bool(script.returncode is None and list(tmp_path.glob("g032-crash-*/1.started")) and seen)
        assert diagnostic_ok, "no worker was running before the SIGKILL, or the script ended first; this proves nothing"
    finally:
        script.kill()
        script.wait(timeout=30)
    deadline = time.monotonic() + 30
    while crash_pids() and time.monotonic() < deadline:
        time.sleep(0.2)
    left = crash_pids()
    if left:
        print(f"stray crash-run pid(s) {sorted(left)} outlived the SIGKILLed script; not signalled by the test")
    diagnostic_ok = bool(not left)
    assert diagnostic_ok, "a server or worker of the SIGKILLed crash script outlived it (pids printed above)"
