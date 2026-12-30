"""Disk contents must never grant authority to signal a process group."""
import os
import signal
import subprocess
import sys

import pytest

from apu import work

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='POSIX process groups')
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")



@pytest.mark.parametrize('replacement', ['substituted', 'stale', 'symlink'])
def test_stop_ignores_untrusted_group_file(tmp_path, monkeypatch, replacement):
    child = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
    child.wait(timeout=10)
    record = tmp_path / 'group'
    # Synthetic values are observed only by a spy, never passed to the OS.
    target = tmp_path / 'target'
    target.write_text(str(child.pid if replacement == 'stale' else 900000001))
    if replacement == 'symlink':
        record.symlink_to(target)
    else:
        record.write_text(target.read_text())
    signals = []
    monkeypatch.setattr(os, 'killpg', lambda *args: signals.append(args))
    work.stop_child(child, record)
    assert signals == [], 'file contents must not authorize any group signal after reap'


def test_owned_child_is_still_stopped():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             start_new_session=True)
    try:
        work.stop_child(child)
        stopped = child.returncode is not None
        assert stopped, 'owned child was not stopped'
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def anchor_model(monkeypatch):
    import threading
    from types import SimpleNamespace
    calls = []
    proc = SimpleNamespace(pid=900000002, returncode=None, _apu_anchor=True,
                           _apu_stop_lock=threading.Lock())
    def wait():
        calls.append('reap')
        proc.returncode = 0
    proc.wait = wait
    monkeypatch.setattr(os, 'waitid', lambda *args: calls.append('observe'))
    monkeypatch.setattr(os, 'getpgid', lambda pid: pid)
    monkeypatch.setattr(os, 'getsid', lambda pid: pid)
    monkeypatch.setattr(os, 'killpg', lambda pid, sig: calls.append(sig))
    clock = [0.0]
    def grace(seconds):          # a fake clock: one grace poll passes the whole deadline
        calls.append('grace')
        clock[0] += 10
    monkeypatch.setattr(work, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=grace))
    return proc, calls


@needs_waitid
def test_anchor_signals_before_reap_and_double_stop_is_inert(monkeypatch):
    proc, calls = anchor_model(monkeypatch)
    work.stop_child(proc)
    ordered = calls == ['observe', signal.SIGTERM, 'observe', 'grace', signal.SIGKILL, 'reap']
    assert ordered, 'signals must precede reap'
    before = list(calls)
    work.stop_child(proc)
    inert = calls == before
    assert inert, 'double stop must be inert'


@needs_waitid
def test_auto_reaped_anchor_never_authorizes_group_signal(monkeypatch):
    proc, calls = anchor_model(monkeypatch)
    def no_child(*args):
        raise ChildProcessError()
    monkeypatch.setattr(os, 'waitid', no_child)
    with pytest.raises(work.WorkError, match='ownership lost'):
        work.stop_child(proc)
    refused = calls == []
    assert refused, 'lost ownership must not signal'


def test_sigchld_ignore_refused_before_spawn(monkeypatch):
    monkeypatch.setattr(signal, 'getsignal', lambda sig: signal.SIG_IGN)
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kw: pytest.fail('spawn after SIGCHLD refusal'))
    with pytest.raises(work.WorkError, match='SIGCHLD'):
        work._require_child_ownership()


@needs_waitid
def test_kernel_auto_reap_refused_even_when_python_reports_default(monkeypatch):
    from types import SimpleNamespace
    waited = []
    monkeypatch.setattr(signal, 'getsignal', lambda sig: signal.SIG_DFL)
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kw:
                        SimpleNamespace(pid=900000003, wait=lambda: waited.append(True)))
    def no_child(*args):
        raise ChildProcessError()
    monkeypatch.setattr(os, 'waitid', no_child)
    with pytest.raises(work.WorkError, match='retained child'):
        work._require_child_ownership()
    assert waited == [True]


def test_ipc_pid_fields_supply_no_authority(monkeypatch):
    import io
    import json
    from types import SimpleNamespace
    from apu import harness
    import apu.run as runner
    seen, writes = [], []
    data = dict(spec={}, base='.', harness='echo', prompt='hello', pid=900000004, pgid=900000005)
    monkeypatch.setattr(os, 'getpid', lambda: 900000002)
    monkeypatch.setattr(os, 'getpgrp', lambda: 900000002)
    monkeypatch.setattr(os, 'getsid', lambda pid: 900000002)
    monkeypatch.setattr(sys, 'argv', ['apu.work', '41', '42'])
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(data)))
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(os, 'write', lambda fd, value: writes.append((fd, value)))
    monkeypatch.setattr(os, 'close', lambda fd: None)
    monkeypatch.setattr(work.threading, 'Thread', lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(harness, 'WORK_GROUP', False)
    monkeypatch.setattr(runner, 'run', lambda *args, **kw:
                        SimpleNamespace(answer='ok', seconds=0, first_token=0, cache_lines=[]))
    monkeypatch.setattr(os, 'killpg', lambda *args: seen.append(args))
    def done():
        raise InterruptedError()
    monkeypatch.setattr(signal, 'pause', done)
    with pytest.raises(InterruptedError):
        work._execute()
    assert writes == [(41, b'0')]
    assert seen == []


@needs_waitid
def test_parent_eof_stops_owned_anchor(tmp_path):
    import json
    import select
    import threading
    from test_fix_work_sigterm import spec_with_repo
    done_r, done_w = os.pipe()
    life_r, life_w = os.pipe()
    proc = subprocess.Popen([sys.executable, '-m', 'apu.work', str(done_w), str(life_r)],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True,
                            pass_fds=(done_w, life_r))
    proc._apu_anchor = True
    proc._apu_stop_lock = threading.Lock()
    os.close(done_w)
    os.close(life_r)
    try:
        proc.stdin.write(json.dumps(dict(spec=spec_with_repo(tmp_path), base=str(tmp_path),
                                        harness='echo', prompt='hi')).encode())
        proc.stdin.close()
        assert select.select([done_r], [], [], 15)[0], 'anchor did not finish model work'
        assert os.read(done_r, 1) == b'0'
        # Completion retains the direct child; EOF, not a numeric message, stops it.
        assert os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
        os.close(life_w)
        life_w = None
        assert proc.wait(timeout=10) == -signal.SIGKILL
    finally:
        if proc.returncode is None:
            work.stop_child(proc)
        os.close(done_r)
        if life_w is not None:
            os.close(life_w)
