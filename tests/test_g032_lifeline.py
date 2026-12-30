"""The g032 lifeline shim holds a TERM that arrives between its Popen and the loop (secrev NIT 1 on apu #95).

The shim used to install its SIGINT/SIGTERM handlers only after Popen returned, so a TERM in that gap took the
default action: the shim died and its child, in the shim's group but no longer held by anyone, ran on. The test
makes the gap deterministic: inside the shim process, a wrapped Popen returns only after the test has sent the
TERM. The test signals only the shim it started, through its own Popen handle, and at the end kills only the group
that shim leads (the shim is unreaped until then, so its pid is still the group's).
"""
import os
import signal
import subprocess
import sys
import time

from g032_script_runner import INTEGRATION, needs_waitid

# The child: records that its TERM handler is in place, and on TERM records that and exits 7.
CHILD = r"""
import pathlib, signal, sys, time
base = pathlib.Path(sys.argv[1])
def on_term(_sig, _frame):
    (base / 'child-term').write_text('1')
    sys.exit(7)
signal.signal(signal.SIGTERM, on_term)
(base / 'child-ready').write_text('1')
time.sleep(60)
"""

# Runs the real shim's main() with Popen wrapped: the wrapper starts the child, waits until the child's handler is
# in place, then marks the gap and holds there until the test says go (the TERM has been sent by then).
SHIM_WITH_GAP = r"""
import pathlib, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
base = pathlib.Path(sys.argv[2])
import g032_lifeline
real_popen = subprocess.Popen
def popen_with_gap(*args, **kwargs):
    child = real_popen(*args, **kwargs)
    deadline = time.monotonic() + 30
    while not (base / 'child-ready').exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    (base / 'in-gap').write_text('1')
    deadline = time.monotonic() + 30
    while not (base / 'go').exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return child
g032_lifeline.subprocess.Popen = popen_with_gap
sys.argv = ['g032_lifeline.py'] + sys.argv[3:]
g032_lifeline.main()
"""


def wait_for(path, seconds=30):
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.exists()


def wait_unreaped(proc, seconds=30):
    """The shim's exit status once it has ended, read with WNOWAIT so it stays unreaped (its pid, and so its
    group id, cannot be reused before the test's final group kill); None if it is still running."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        if info is not None:
            return info
        time.sleep(0.02)
    return None


@needs_waitid
def test_a_term_between_popen_and_the_loop_reaches_the_child(tmp_path):
    shim = subprocess.Popen([sys.executable, "-I", "-c", SHIM_WITH_GAP, str(INTEGRATION), str(tmp_path),
                             sys.executable, "-I", "-c", CHILD, str(tmp_path)],
                            stdin=subprocess.PIPE, start_new_session=True)
    try:
        diagnostic_ok = bool(wait_for(tmp_path / "in-gap"))
        assert diagnostic_ok, "the shim never reached the point right after Popen; the test proves nothing"
        shim.send_signal(signal.SIGTERM)
        time.sleep(0.3)  # the default action, if no handler is in place yet, has killed the shim by now
        (tmp_path / "go").write_text("1")
        ended = wait_unreaped(shim)
        killed_by_term = bool(ended and ended.si_code == os.CLD_KILLED and ended.si_status == signal.SIGTERM)
        diagnostic_ok = bool(not killed_by_term)
        assert diagnostic_ok, "a TERM right after Popen killed the shim and left its child unheld"
        diagnostic_ok = bool(ended and ended.si_code == os.CLD_EXITED and ended.si_status == 7
                             and (tmp_path / "child-term").exists())
        assert diagnostic_ok, "the TERM sent in the gap was not passed on to the child"
    finally:
        shim.stdin.close()
        # The shim leads the group its child shares and is still unreaped (only WNOWAIT reads above), so this
        # reaches only what the test started; then the shim is reaped.
        try:
            os.killpg(shim.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # macOS refuses a group of zombies only (cycle-7 Mac report), as g032_script_runner allows
        shim.wait(timeout=30)
