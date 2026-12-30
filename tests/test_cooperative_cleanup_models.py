"""File PID values never authorize cleanup signals; model all processes/signals."""
import os
from pathlib import Path
import signal
import sys
import threading
from types import SimpleNamespace

import pytest
import test_fix_harness_group as group
import test_fix_harness_group_kill as group_kill
import test_fix_harness_group_record as record

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX process groups and signals')


@pytest.mark.parametrize('module', [group, group_kill])
@pytest.mark.parametrize('live', [False, True])
def test_cleanup_ignores_marker_pids_and_requests_owned_exit(tmp_path, monkeypatch, live, module):
    signals, waits = [], []
    monkeypatch.setattr(module, 'alive', lambda pid: True)  # numbers may now name bystanders
    monkeypatch.setattr(module.os, 'kill', lambda *args: signals.append(('kill', *args)))
    monkeypatch.setattr(module.os, 'killpg', lambda *args: signals.append(('killpg', *args)))
    proc = SimpleNamespace(pid=41001, _apu_test_root=tmp_path,
                           poll=lambda: None if live else 0,
                           wait=lambda **kw: waits.append(kw))
    module.cleanup(proc, 1, -1, 41002)
    assert signals == [], 'cleanup must never signal numeric marker IDs'
    assert (tmp_path / 'fixture-stop').exists(), 'cooperative exit was not requested'
    assert waits, 'owned launcher must be reaped'


def scenario(tmp_path, monkeypatch, *, parent=41001, leak=False):
    raw, owned = [], []
    proc = SimpleNamespace(pid=41001, returncode=None)
    def crash():
        owned.append(41001)
        proc.returncode = -signal.SIGKILL
    proc.kill = crash
    monkeypatch.setattr(record.subprocess, 'Popen', lambda *a, **kw: proc)
    monkeypatch.setattr(record.os, 'kill', lambda *args: raw.append(('kill', *args)))
    monkeypatch.setattr(record.os, 'killpg', lambda *args: raw.append(('killpg', *args)))
    monkeypatch.setattr(record, 'spec_with_repo', lambda root: record.SPEC)
    monkeypatch.setattr(record, 'alive', lambda pid: leak)
    monkeypatch.setattr(record.os, 'getpgid', lambda pid: 41001)
    ticks = iter(range(0, 10000, 10))
    monkeypatch.setattr(record.time, 'monotonic', lambda: next(ticks))
    def execute(*args, **kw):
        record.subprocess.Popen([sys.executable, '-m', 'apu.work'], start_new_session=True,
                                env={record.harness.GROUP_FILE_ENV: str(tmp_path / 'owned-group')})
        (tmp_path / 'owned-group').write_text('41002')
        for name, pid in [('parent', parent), ('claude', 41002), ('grandchild', 41003)]:
            (tmp_path / (name + '.pid')).write_text(str(pid))
        raise record.work.WorkError('model goal exited')
    monkeypatch.setattr(record.work, 'execute', execute)
    class Worker:
        def __init__(self, target, **kwargs): self.target = target
        def start(self): self.target()
        def join(self, **kwargs): pass
        def is_alive(self): return False
    monkeypatch.setattr(record, 'threading', SimpleNamespace(Thread=Worker, Event=threading.Event))
    return raw, owned


@pytest.mark.parametrize('parent', [0, 1, -1, 41009])
def test_goal_fault_refuses_unowned_parent_marker(tmp_path, monkeypatch, parent):
    raw, owned = scenario(tmp_path, monkeypatch, parent=parent)
    with pytest.raises(AssertionError):
        record.test_goal_group_sigkilled_from_outside_then_stop_child_ends_claude_and_its_grandchild(tmp_path, monkeypatch)
    assert raw == [] and owned == [], 'unowned parent marker must not trigger the fault signal'


@pytest.mark.parametrize('leak', [False, True])
def test_goal_fault_uses_owned_process_and_cleanup_never_signals_files(tmp_path, monkeypatch, leak):
    raw, owned = scenario(tmp_path, monkeypatch, leak=leak)
    if leak:
        with pytest.raises(AssertionError, match='outlived'):
            record.test_goal_group_sigkilled_from_outside_then_stop_child_ends_claude_and_its_grandchild(tmp_path, monkeypatch)
    else:
        record.test_goal_group_sigkilled_from_outside_then_stop_child_ends_claude_and_its_grandchild(tmp_path, monkeypatch)
    assert raw == [], 'file-derived process signal escaped the owned fault/cleanup boundary'
    assert owned == [41001], 'the deliberate fault must still kill the owned goal'
    assert (tmp_path / 'fixture-stop').exists(), 'cleanup must request fixture exit even after failure'


@pytest.mark.parametrize('module', [group, record], ids=['group', 'record'])
@pytest.mark.parametrize('reaped', [True, False], ids=['owned-orphan-reaped', 'still-live'])
def test_liveness_uses_namespace_local_process_evidence(monkeypatch, module, reaped):
    calls = []
    def waitpid(pid, flags):
        calls.append(('waitpid', pid))
        return (pid if reaped else 0, 0)
    def kill(pid, sig):
        assert sig == 0
        calls.append(('kill', pid))
    def no_host_entry(): raise FileNotFoundError()
    monkeypatch.setattr(module.os, 'waitpid', waitpid)
    monkeypatch.setattr(module.os, 'kill', kill)
    monkeypatch.setattr(module, 'Path', lambda path: SimpleNamespace(read_text=no_host_entry))
    assert module.alive(41002) is not reaped, 'host /proc cannot classify a namespace PID'
    expected = [('waitpid', 41002)] + ([] if reaped else [('kill', 41002)])
    diagnostic_ok = bool(calls == expected)
    assert diagnostic_ok, 'a reaped target must retire before any further probe'
