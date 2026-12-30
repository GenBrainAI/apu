"""No test daemon outlives its test (apu #171 CSO N1): the shared stop retries and proves the server gone, and
the conftest backstop errors on any process left holding a test's tmp_path, naming it and signalling nothing."""
import os
import sys
import time

import pytest

import t4_harness
from daemon_teardown import holders, _sweep
from t4_harness import live  # noqa: F401  (the real detached server and queue of the T4 journey)

# Both need /proc: without it (macOS, Windows) holders() is [] and R1 would pass vacuously, and R2 has no start
# time to name.
POSIX = pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='a detached server read back through /proc')


def _server_pid():
    status = t4_harness.run('server', 'status')
    assert status.returncode == 0, 'the fixture server is not up'
    pids = [line.split(':', 1)[1].strip() for line in status.stdout.splitlines() if line.startswith('pid:')]
    assert len(pids) == 1 and pids[0].isdigit(), 'server status names no single pid'
    return int(pids[0])


@POSIX
def test_two_failed_stop_starts_leave_no_server(live, monkeypatch, tmp_path):
    """R1: the first two `server stop` starts fail (quiet_start() turns a failed start into RuntimeError). The
    journey's teardown must still stop the server: no process may hold the test's dir afterwards."""
    real, failed = t4_harness.run, []

    def failing(*args, cwd=None):
        if args[:2] == ('server', 'stop') and len(failed) < 2:
            failed.append(args)
            raise RuntimeError('a child process failed to start or to finish')
        return real(*args, cwd=cwd)

    monkeypatch.setattr(t4_harness, 'run', failing)
    try:
        live.close()
    except (RuntimeError, AssertionError, pytest.fail.Exception):
        pass
    finally:
        monkeypatch.setattr(t4_harness, 'run', real)
        left = holders([tmp_path])
        if left:  # the red: clean up by the server's own stop, never by a signal
            real('server', 'stop')
    assert left == [], 'the server outlived two failed stop starts'
    assert len(failed) == 2, 'the two forced stop failures did not both happen'
    assert real('server', 'status').returncode == 7, 'the server is still up after the journey closed'


@POSIX
def test_known_negative_a_server_left_running_is_named_and_not_signalled(live, tmp_path):
    """R2: a server that nobody has stopped yet is what the backstop must refuse, by pid and start time, and it
    must signal nothing: the server is still up afterwards, and the journey's teardown then stops it."""
    from daemon_teardown import no_leak  # the backstop; it does not exist before this fix
    pid = _server_pid()
    start = _sweep()._start_time(pid)
    assert start is not None, 'no start time for the server pid'
    with pytest.raises(pytest.fail.Exception) as refused:
        no_leak(tmp_path, 'planted')
    reason = str(refused.value)
    assert f'pid {pid} start {start}' in reason, 'the backstop did not name the server by pid and start time'
    assert 'Nothing was signalled' in reason, 'the backstop reason does not say it signalled nothing'
    assert _server_pid() == pid, 'the backstop touched the server it named'


def test_every_test_runs_the_backstop(request):
    """R2 wiring: the conftest backstop is autouse, so every test (this one too) runs it after its teardown."""
    assert 'no_leaked_daemon' in request.fixturenames, 'tests/conftest.py does not run the leak backstop'


def test_the_backstop_runs_after_every_patch_is_undone(monkeypatch):
    """The backstop reads the clock where /proc exists. A test may have replaced time.monotonic for the whole
    process, so monkeypatch must be undone first; otherwise the backstop reads the test's stand-in and errors."""
    conftest, clock = sys.modules['conftest'], time.monotonic
    real = conftest.no_leak

    def looked_at(root, what):  # called by this test's own backstop, in its teardown
        conftest.no_leak = real
        undone = time.monotonic is clock
        assert undone, 'the leak backstop runs while the test\'s patches are still in place'
        real(root, what)

    conftest.no_leak = looked_at
    monkeypatch.setattr(time, 'monotonic', lambda: clock())
