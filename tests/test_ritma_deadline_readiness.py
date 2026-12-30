"""Inert slow-step models of the live Ritma timeout acceptance tests."""
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import pytest
from apu import harness
import client_deadline_fixture as helper
import test_ritma_targets as targets

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX client harnesses')


@pytest.mark.parametrize('target', ['codex', 'cursor'])
@pytest.mark.parametrize('delay', ['entry', 'return'])
def test_model_ritma_deadline_observes_entry(tmp_path, monkeypatch, capsys, target, delay):
    record = tmp_path / f'{target}-call.json'
    state = {'ready': False, 'dead': False, 'clock': 0, 'runs': 0}
    calls, timers = [], []
    def publish():
        if not state['dead']:
            Path(str(record) + '.child').write_text('41002')
            Path(str(record) + '.ready').write_text('41002')
            state['ready'] = True
    class Output(io.BytesIO):
        def read(self, size=-1):
            publish()
            for timer in timers:
                if timer.armed:
                    timer.armed = False
                    timer.function()
            return super().read(size)
    class Process:
        pid = 41001
        returncode = None  # as a real Popen: set only by a reap, which this model never does before the deadline
        stdout = Output()
        def poll(self): return -signal.SIGKILL if state['dead'] else None
        def wait(self, *args, **kwargs): return self.poll()
        def kill(self): kill(self.pid, signal.SIGKILL)
    def killpg(pid, sig):
        calls.append((pid, sig, state['ready']))
        state['dead'] = True
    def kill(pid, sig):
        calls.append((pid, sig, state['ready']))
        if sig == 0 and state['dead']:
            raise ProcessLookupError()
    def no_child(*args): raise ChildProcessError()
    class Timer:
        def __init__(self, interval, function):
            assert interval == 2
            self.function, self.armed = function, False
            timers.append(self)
        def start(self):
            if delay == 'entry': self.function()
            else: self.armed = True
        def cancel(self): self.armed = False
    class Watchdog:
        def __init__(self, *args): pass
        def start(self): pass
        def cancel(self): pass
        def join(self): pass
    def run_model(tmp, config):
        state['runs'] += 1
        assert config['limits']['max_seconds'] == 2
        adapter = harness.ClaudeCodeHarness()
        adapter.name, adapter.max_seconds = target, 2
        try:
            adapter.supervise(['inert-target'], tmp, {}, None)
        except harness.HarnessError as error:
            print(str(error), file=sys.stderr)
            if delay == 'return': state['clock'] += 60
            return 1
        pytest.fail('modeled product did not report its deadline')
    # Repository/compiler setup is outside this scheduling model. The companion
    # live case still exercises real CLI setup, Ritma config and target delegation.
    monkeypatch.setattr(targets, 'spec', lambda tmp, config, target: config)
    monkeypatch.setattr(targets, 'run', run_model)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: Process())
    monkeypatch.setattr(os, 'kill', kill)
    monkeypatch.setattr(os, 'killpg', killpg)
    monkeypatch.setattr(os, 'waitpid', no_child)
    monkeypatch.setattr(threading, 'Timer', Timer)
    monkeypatch.setattr(helper, 'WatchdogTimer', Watchdog)
    monkeypatch.setattr(time, 'sleep', lambda duration: publish())
    monkeypatch.setattr(time, 'monotonic', lambda: state['clock'])
    targets.test_max_seconds_stops_a_hanging_target_cli_and_its_children(tmp_path, monkeypatch, capsys, target)
    assert state['runs'] == 1
    terminating = [call for call in calls if call[1] != 0]
    assert terminating and all(call[2] for call in terminating), 'deadline preceded child entry'
    if delay == 'return': assert state['clock'] == 60


@pytest.mark.parametrize('target', ['codex', 'cursor'])
def test_live_ritma_deadline(tmp_path, monkeypatch, capsys, target):
    targets.env.__wrapped__(tmp_path, monkeypatch)
    targets.test_max_seconds_stops_a_hanging_target_cli_and_its_children(tmp_path, monkeypatch, capsys, target)
