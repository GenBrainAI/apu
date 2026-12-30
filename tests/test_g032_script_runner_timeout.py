"""A wrapper timeout ends the script's whole process group, so its servers and workers are not orphaned.

The test sends no signal itself: it finds the script's child by a unique marker in its argv with ps only, and on
failure reports the stray pid instead of killing it.
"""
import signal
import subprocess
import sys
import time
import uuid

import pytest

import g032_script_runner
from g032_script_runner import run_held_group

HANGS_WITH_A_CHILD = """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', sys.argv[2]])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
print('started', flush=True)
time.sleep(300)
"""


def marked_pids(marker):
    ps = subprocess.run(["ps", "-ww", "-eo", "pid=,stat=,args="], capture_output=True, text=True, timeout=30)
    diagnostic_ok = bool(ps.returncode == 0 and ps.stdout.strip())
    assert diagnostic_ok, "ps gave no process list"
    rows = [line.split(None, 2) for line in ps.stdout.splitlines()]
    return [int(pid) for pid, stat, *args in rows if not stat.startswith("Z") and marker in " ".join(args)]


def test_a_timeout_leaves_no_child_of_the_script_running(tmp_path):
    marker = f"g032-runner-sleeper-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "hangs.py"
    script.write_text(HANGS_WITH_A_CHILD)
    returncode, stdout = run_held_group([sys.executable, str(script), str(pid_file), marker],
                                        cwd=tmp_path, timeout=3)
    diagnostic_ok = bool(returncode is None and "started" in stdout)
    assert diagnostic_ok, "the hanging script did not time out after starting its child"
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while marked_pids(marker) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = marked_pids(marker)
    if left:
        print(f"stray sleeper pid(s) {left} left running (child {child}); not signalled by the test")
    diagnostic_ok = bool(not left)
    assert diagnostic_ok, "a child of the timed-out script was left running (its pid is printed above)"


def test_a_script_that_ends_in_time_returns_its_code_and_output(tmp_path):
    script = tmp_path / "quick.py"
    script.write_text("print('a'); print('{\"result\": \"pass\"}'); raise SystemExit(3)\n")
    assert run_held_group([sys.executable, str(script)], cwd=tmp_path, timeout=30) == (3, 'a\n{"result": "pass"}\n')


# A script whose child runs in its own session (as g032_crash.py launches its server and workers): only the script's
# own cleanup can reach it, so a timeout must give the script a SIGTERM it can handle before the SIGKILL
# (secrev triage item 8, 2026-11-19).
STARTS_A_SESSION_AND_HANGS = """
import pathlib, signal, subprocess, sys, time
def ended(*_):
    raise SystemExit(143)
signal.signal(signal.SIGTERM, ended)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', sys.argv[2]],
                         stdout=subprocess.DEVNULL, start_new_session=True)
try:
    pathlib.Path(sys.argv[1]).write_text(str(child.pid))
    print('started', flush=True)
    time.sleep(300)
finally:
    child.terminate()
    child.wait(timeout=10)
"""

# A script that exits while a child of its own group still holds its stdout: the read times out with the script a
# zombie. poll() would reap it and skip the kill; the group must be killed while the script still pins it.
EXITS_LEAVING_A_CHILD_ON_STDOUT = """
import pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', sys.argv[2]])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
print('started', flush=True)
"""


def _none_left(marker, child):
    deadline = time.monotonic() + 10
    while marked_pids(marker) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = marked_pids(marker)
    if left:
        print(f"stray pid(s) {left} left running (child {child}); not signalled by the test")
    return not left


def test_a_timeout_lets_the_script_stop_a_child_in_another_session(tmp_path):
    marker = f"g032-runner-session-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "session.py"
    script.write_text(STARTS_A_SESSION_AND_HANGS)
    returncode, stdout = run_held_group([sys.executable, str(script), str(pid_file), marker], cwd=tmp_path, timeout=3)
    diagnostic_ok = bool(returncode is None and "started" in stdout)
    assert diagnostic_ok, "the hanging script did not time out after starting its child"
    diagnostic_ok = bool(_none_left(marker, int(pid_file.read_text())))
    assert diagnostic_ok, "a child the script started in its own session outlived the timeout (pid printed above)"


def test_a_timeout_after_the_script_exited_still_kills_its_group(tmp_path):
    marker = f"g032-runner-stdout-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "exits.py"
    script.write_text(EXITS_LEAVING_A_CHILD_ON_STDOUT)
    returncode, _ = run_held_group([sys.executable, str(script), str(pid_file), marker], cwd=tmp_path, timeout=3)
    diagnostic_ok = bool(returncode is None)
    assert diagnostic_ok, "the read of the script's stdout did not time out"
    diagnostic_ok = bool(_none_left(marker, int(pid_file.read_text())))
    assert diagnostic_ok, "a child of the exited script's group outlived the timeout (pid printed above)"


# A script whose group ignores SIGTERM: only the SIGKILL after the grace wait ends it. An interrupt or a ps failure
# inside that wait must not skip the SIGKILL (CSO-CHANGES B1 on apu #92, 2026-11-19); the control is uninterrupted.
IGNORES_TERM_WITH_A_CHILD = """
import pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', sys.argv[2]])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
print('started', flush=True)
time.sleep(300)
"""


@pytest.mark.parametrize("failure", [None, KeyboardInterrupt, subprocess.TimeoutExpired])
def test_a_failure_in_the_grace_wait_still_kills_the_group(tmp_path, monkeypatch, failure):
    marker = f"g032-runner-grace-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "ignores.py"
    script.write_text(IGNORES_TERM_WITH_A_CHILD)
    probes = []
    real_running = g032_script_runner._running

    def running(pid):               # ONE failure, at the first probe of the grace wait (SIGTERM is sent and ignored)
        probes.append(pid)
        if failure is None or len(probes) > 1:
            return real_running(pid)
        raise failure(*(["ps", 30] if failure is subprocess.TimeoutExpired else []))

    monkeypatch.setattr(g032_script_runner, "_running", running)
    monkeypatch.setattr(g032_script_runner, "TERM_GRACE_SECONDS", 2)
    argv = [sys.executable, str(script), str(pid_file), marker]
    if failure is None:
        returncode, stdout = run_held_group(argv, cwd=tmp_path, timeout=3)
        diagnostic_ok = bool(returncode is None and "started" in stdout)
        assert diagnostic_ok, "control: the TERM-ignoring script did not time out after starting its child"
    else:
        with pytest.raises(failure):
            run_held_group(argv, cwd=tmp_path, timeout=3)
    diagnostic_ok = bool(probes)
    assert diagnostic_ok, "the runner never reached the grace wait"
    diagnostic_ok = bool(_none_left(marker, int(pid_file.read_text())))
    assert diagnostic_ok, "a TERM-ignoring member outlived a failure in the grace wait (pid printed above)"


@pytest.mark.parametrize("failure", [None, KeyboardInterrupt])
def test_an_interrupt_in_the_first_wait_still_kills_the_group(tmp_path, monkeypatch, failure):
    """CSO N1 on apu #92 (pre-existing): an interrupt during the FIRST communicate(timeout=...) left without any
    signal, so the script's TERM-ignoring group outlived the run. The control is the uninterrupted timeout."""
    marker = f"g032-runner-first-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "ignores.py"
    script.write_text(IGNORES_TERM_WITH_A_CHILD)
    real_popen = subprocess.Popen
    waits = []

    class Popen(real_popen):        # only the run's own leader (its argv carries the marker) is interrupted, once
        def communicate(self, *args, **kwargs):
            if failure is not None and marker in " ".join(map(str, self.args)) and not waits:
                waits.append(self.pid)
                deadline = time.monotonic() + 10
                while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                raise failure
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(g032_script_runner.subprocess, "Popen", Popen)
    argv = [sys.executable, str(script), str(pid_file), marker]
    if failure is None:
        returncode, stdout = run_held_group(argv, cwd=tmp_path, timeout=3)
        diagnostic_ok = bool(returncode is None and "started" in stdout)
        assert diagnostic_ok, "control: the TERM-ignoring script did not time out after starting its child"
    else:
        with pytest.raises(failure):
            run_held_group(argv, cwd=tmp_path, timeout=30)
        diagnostic_ok = bool(waits)
        assert diagnostic_ok, "the run's first wait was never reached"
    diagnostic_ok = bool(_none_left(marker, int(pid_file.read_text())))
    assert diagnostic_ok, "a TERM-ignoring member outlived an interrupt in the first wait (pid printed above)"


def interrupt_first_wait(monkeypatch, marker, pid_file, failure):
    """Raise failure once from the first communicate() of the run's own leader, after its child is started."""
    real_popen = subprocess.Popen
    waits = []

    class Popen(real_popen):
        def communicate(self, *args, **kwargs):
            if marker in " ".join(map(str, self.args)) and not waits:
                waits.append(self.pid)
                deadline = time.monotonic() + 10
                while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                raise failure
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(g032_script_runner.subprocess, "Popen", Popen)
    return waits


def test_an_interrupt_in_the_first_wait_lets_the_script_stop_its_sessions(tmp_path, monkeypatch):
    """apu #92 CSO delta N1: an interrupt in the first wait went straight to SIGKILL, so a script that stops its
    own-session children on SIGTERM (as g032_crash.py does) never got to; the timeout path already sent TERM first.
    The script here records nothing, so only its own cleanup can stop the child."""
    marker = f"g032-runner-first-term-{uuid.uuid4().hex}"
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "session.py"
    script.write_text(STARTS_A_SESSION_AND_HANGS)
    waits = interrupt_first_wait(monkeypatch, marker, pid_file, KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        run_held_group([sys.executable, str(script), str(pid_file), marker], cwd=tmp_path, timeout=30)
    diagnostic_ok = bool(waits)
    assert diagnostic_ok, "the run's first wait was never reached"
    diagnostic_ok = bool(_none_left(marker, int(pid_file.read_text())))
    assert diagnostic_ok, "an interrupt skipped the SIGTERM the script needs to stop its own session (pid printed above)"


# secrev NIT 1 on apu #94: a leader already reaped is never signalled, since its group id may be reused. Pinned with a
# killpg spy (the spy sends nothing), so removing the returncode guard in _stop_group fails these rows.
@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired, KeyboardInterrupt])
def test_a_reaped_leader_is_never_signalled(tmp_path, monkeypatch, failure):
    real_popen = subprocess.Popen
    reaped = []

    class Popen(real_popen):        # the first wait reaps the leader, then fails (a timeout or an interrupt)
        def communicate(self, *args, **kwargs):
            if not reaped:
                self.wait(timeout=30)
                reaped.append(self.returncode)
                raise failure(*([self.args, 3] if failure is subprocess.TimeoutExpired else []))
            return super().communicate(*args, **kwargs)

    signals = []
    monkeypatch.setattr(g032_script_runner.subprocess, "Popen", Popen)
    monkeypatch.setattr(g032_script_runner.os, "killpg", lambda pid, sig: signals.append(sig))
    argv = [sys.executable, "-c", "print('ended')"]
    if failure is subprocess.TimeoutExpired:
        returncode, stdout = run_held_group(argv, cwd=tmp_path, timeout=3)
        diagnostic_ok = bool(returncode is None and stdout == "")
        assert diagnostic_ok, "a timeout after the reap did not end the run without a read"
    else:
        with pytest.raises(failure):
            run_held_group(argv, cwd=tmp_path, timeout=3)
    diagnostic_ok = reaped == [0]
    assert diagnostic_ok, "the first wait did not reap the leader"
    diagnostic_ok = not signals
    assert diagnostic_ok, "a reaped leader's group was signalled"


def test_the_killpg_spy_sees_an_unreaped_leader(tmp_path, monkeypatch):
    """Control for the row above: the same spy records the group signals of a leader that is still unreaped."""
    real_popen = subprocess.Popen
    leaders = []

    class Popen(real_popen):        # the first wait fails at once, leaving the leader running and unreaped
        def communicate(self, *args, **kwargs):
            if not leaders:
                leaders.append(self)
                raise KeyboardInterrupt
            return super().communicate(*args, **kwargs)

    signals = []

    def spy(pid, sig):              # records, then ends the held leader through its own handle
        signals.append(sig)
        if sig == signal.SIGKILL:
            leaders[0].kill()

    monkeypatch.setattr(g032_script_runner.subprocess, "Popen", Popen)
    monkeypatch.setattr(g032_script_runner.os, "killpg", spy)
    monkeypatch.setattr(g032_script_runner, "TERM_GRACE_SECONDS", 1)
    with pytest.raises(KeyboardInterrupt):
        run_held_group([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path, timeout=30)
    diagnostic_ok = signals == [signal.SIGTERM, signal.SIGKILL]
    assert diagnostic_ok, "the spy did not see the TERM and KILL of an unreaped leader"
