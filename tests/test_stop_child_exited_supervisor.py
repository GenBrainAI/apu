"""APU PR #86, CSO B1: cleanup failed open once the supervisor had exited. stop_child asked getpgid/getsid about the
exited, unreaped supervisor; macOS answers ESRCH for an exited process, so the worker raised 'ownership lost',
skipped the group kill and orphaned the harness's grandchildren. Once waitid(WNOWAIT) returns the retained exited
supervisor its pid is pinned (a session leader never leaves its group), so stop_child kills the group directly.

Every signal here goes to a group this test spawned and still holds unreaped; no pid is read from a file. A
grandchild's death is seen as EOF on a pipe it holds, so the test never signals or probes it by number.
"""
import errno
import os
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

from apu import work

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='POSIX process groups')
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")


SUPERVISOR = '''
import os, subprocess, sys
w = int(sys.argv[1])
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], pass_fds=(w,))
os.close(w)
'''   # spawns a grandchild in its own group that holds the pipe's write end, then exits at once


def esrch(pid):
    raise ProcessLookupError(errno.ESRCH, 'No such process')   # what macOS answers for an exited process


def exited_supervisor():
    """A held supervisor that has exited (retained, not reaped) and left a live grandchild in its group."""
    r, w = os.pipe()
    proc = subprocess.Popen([sys.executable, '-c', SUPERVISOR, str(w)], start_new_session=True, pass_fds=(w,))
    os.close(w)
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()
    deadline = time.monotonic() + 20
    while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
        assert time.monotonic() < deadline, 'supervisor did not exit'
        time.sleep(.02)
    assert not select.select([r], [], [], 0)[0], 'grandchild must still be alive before stop_child'
    return proc, r


def cleanup(proc, r):
    if proc.returncode is None:              # still ours and unreaped, so the group id is still pinned
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: the fixture's Popen, returncode checked above
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)
    os.close(r)


@needs_waitid
def test_exited_supervisor_group_is_killed_when_getpgid_and_getsid_say_esrch(monkeypatch):
    proc, r = exited_supervisor()
    try:
        monkeypatch.setattr(os, 'getpgid', esrch)
        monkeypatch.setattr(os, 'getsid', esrch)
        started = time.monotonic()
        work.stop_child(proc)
        elapsed = time.monotonic() - started
        assert select.select([r], [], [], 10)[0] and os.read(r, 1) == b'', 'grandchild survived stop_child'
        assert proc.returncode is not None, 'the supervisor was not reaped'
        assert elapsed < 2, f'stop of an exited supervisor waited the full grace ({elapsed:.1f}s)'   # N1
    finally:
        monkeypatch.undo()
        cleanup(proc, r)


@needs_waitid
def test_running_supervisor_still_proves_its_group(monkeypatch):
    """The getpgid/getsid proof stays for a running child: ESRCH there is still a refusal with no signal."""
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()
    signals = []
    try:
        monkeypatch.setattr(os, 'getpgid', esrch)
        monkeypatch.setattr(os, 'killpg', lambda *args: signals.append(args))
        with pytest.raises(work.WorkError, match='ownership lost'):
            work.stop_child(proc)
        assert signals == []
    finally:
        monkeypatch.undo()
        proc.kill()
        proc.wait(timeout=10)


@needs_waitid
@pytest.mark.parametrize('late', [0, 3])
@pytest.mark.parametrize('asked', ['getpgid', 'getsid'])
def test_supervisor_that_exits_between_the_two_questions_is_still_ours(monkeypatch, asked, late):
    """It ran when waitid was asked and exits before getpgid or getsid, where macOS answers ESRCH, mostly a moment
    before waitid reports the end (``late`` answers more). It is held unreaped, so it is still ours: stopped and
    reaped, and the goal keeps its result or its real reason."""
    waitid, left = os.waitid, []
    proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE,
                            start_new_session=True)
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()

    def exits_now(pid):
        proc.stdin.close()
        waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)   # exited, retained
        left.extend(range(late))
        esrch(pid)
    try:
        monkeypatch.setattr(os, asked, exits_now)
        monkeypatch.setattr(os, 'waitid', lambda *args: left.pop() and None if left else waitid(*args))
        work.stop_child(proc)
        reaped = proc.returncode == 0
        assert reaped, 'the supervisor that had just exited was not reaped'
    finally:
        monkeypatch.undo()
        if proc.returncode is None:
            proc.kill()
        proc.wait(timeout=10)


def refuse_group(late, left, waitid, proc):
    """killpg as macOS answers it for our own ending supervisor: EPERM, ``late`` answers before waitid reports the end."""
    def killpg(pgid, sig):
        if proc.stdin and not proc.stdin.closed and late is not None:
            proc.stdin.close()
            waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)   # exited, retained
            left.extend(range(late))
        raise PermissionError(errno.EPERM, 'Operation not permitted')
    return killpg


@needs_waitid
@pytest.mark.parametrize('late', [0, 3])
def test_supervisor_that_ends_as_its_group_is_signalled_is_still_ours(monkeypatch, late):
    proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE,
                            start_new_session=True)
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()
    waitid, left = os.waitid, []
    try:
        monkeypatch.setattr(os, 'killpg', refuse_group(late, left, waitid, proc))
        monkeypatch.setattr(os, 'waitid', lambda *args: left.pop() and None if left else waitid(*args))
        work.stop_child(proc)
        reaped = proc.returncode == 0
        assert reaped, 'the supervisor that had just ended was not reaped'
    finally:
        monkeypatch.undo()
        if proc.returncode is None:
            proc.kill()
        proc.wait(timeout=10)


@needs_waitid
def test_a_lasting_refusal_for_a_running_supervisor_is_still_refused(monkeypatch):
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()
    try:
        monkeypatch.setattr(os, 'killpg', refuse_group(None, [], os.waitid, proc))
        monkeypatch.setattr(work, 'STOP_GRACE_SECONDS', .3)
        with pytest.raises(work.WorkError, match='group cleanup refused'):
            work.stop_child(proc)
        running = proc.returncode is None
        assert running, 'a refused supervisor must not be reported as reaped'
    finally:
        monkeypatch.undo()
        proc.kill()
        proc.wait(timeout=10)


@needs_waitid
def test_exited_supervisor_order_without_asking_getpgid(monkeypatch):
    from types import SimpleNamespace
    calls = []
    proc = SimpleNamespace(pid=900000006, returncode=None, _apu_anchor=True, _apu_stop_lock=threading.Lock())
    def wait():
        calls.append('reap')
        proc.returncode = 0
    proc.wait = wait
    monkeypatch.setattr(os, 'waitid', lambda *args: calls.append('observe') or object())   # exited, retained
    monkeypatch.setattr(os, 'getpgid', lambda pid: pytest.fail('getpgid asked about an exited supervisor'))
    monkeypatch.setattr(os, 'getsid', lambda pid: pytest.fail('getsid asked about an exited supervisor'))
    monkeypatch.setattr(os, 'killpg', lambda pid, sig: calls.append((pid, sig)))
    work.stop_child(proc)
    diagnostic_ok = bool(calls == ['observe', (900000006, signal.SIGTERM), 'observe', (900000006, signal.SIGKILL), 'reap'])
    assert diagnostic_ok, 'an exited supervisor was not TERMed, then KILLed, then reaped, in that order'
