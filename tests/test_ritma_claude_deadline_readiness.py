"""Recorder-only startup models and the real local Ritma/Claude timeout path."""
import io
import json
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
import test_ritma as subject

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX client harnesses')


@pytest.mark.parametrize('deferred', [False, True], ids=['entered', 'slow-entry'])
def test_model_claude_deadline_waits_for_entry(tmp_path, monkeypatch, capsys, deferred):
    record = tmp_path / 'claude-calls.jsonl'
    state = {'entered': False, 'dead': False, 'runs': 0}
    configured, signals = {}, []
    def publish():
        if not state['dead'] and not state['entered']:
            record.write_text(json.dumps({'argv': [], 'cwd': 'controlled'}) + '\n')
            Path(str(record) + '.child').write_text('41001')
            Path(str(record) + '.ready').write_text('41001')
            state['entered'] = True
    class Output(io.BytesIO):
        def read(self, size=-1):
            publish()
            return super().read(size)
    class Process:
        pid = 41001
        returncode = None  # as a real Popen: set only by a reap, which this model never does before the deadline
        stdout = Output()
        def poll(self): return -signal.SIGKILL if state['dead'] else None
        def wait(self, *args, **kwargs): return self.poll()
        def kill(self): killpg(self.pid, signal.SIGKILL)
    def popen(*args, **kwargs):
        if not deferred: publish()
        return Process()
    def killpg(pid, sig):
        signals.append((pid, sig, state['entered']))
        state['dead'] = True
    def kill(pid, sig):
        signals.append((pid, sig, state['entered']))
        if sig == 0 and state['dead']: raise ProcessLookupError()
    def waitpid(*args): raise ChildProcessError()
    class Timer:
        def __init__(self, interval, function):
            assert interval == 1
            self.function = function
        def start(self): self.function()
        def cancel(self): pass
    class Watchdog:
        def __init__(self, *args): pass
        def start(self): pass
        def cancel(self): pass
        def join(self): pass
    def main(_argv):
        state['runs'] += 1
        adapter = harness.ClaudeCodeHarness()
        adapter.max_seconds = configured['limits']['max_seconds']
        try:
            adapter.supervise(['inert-claude'], tmp_path, {}, None)
        except harness.HarnessError as error:
            print(str(error), file=sys.stderr)
            return 1
        pytest.fail('modeled product did not report its deadline')
    # Only setup/CLI dispatch is modeled; the product supervisor and live test
    # assertions run unchanged. The companion live test covers the actual dispatch.
    monkeypatch.setattr(subject.cli, 'main', main)
    monkeypatch.setattr(subject, 'ritma_spec', lambda *args: tmp_path / 'unused.yaml')
    monkeypatch.setattr(subprocess, 'Popen', popen)
    monkeypatch.setattr(os, 'kill', kill)
    monkeypatch.setattr(os, 'killpg', killpg)
    monkeypatch.setattr(os, 'waitpid', waitpid)
    monkeypatch.setattr(threading, 'Timer', Timer)
    monkeypatch.setattr(helper, 'WatchdogTimer', Watchdog)
    monkeypatch.setattr(time, 'sleep', lambda duration: publish())
    subject.test_max_seconds_stops_claude(tmp_path, [], record, configured.update, monkeypatch, capsys)
    assert state['runs'] == 1
    terminating = [entry for entry in signals if entry[1] != 0]
    assert terminating and all(entry[2] for entry in terminating), 'deadline preceded Claude entry'


def test_live_ritma_claude_deadline(tmp_path, monkeypatch, capsys):
    subject.cache_dir.__wrapped__(tmp_path, monkeypatch)
    repo = subject.repo.__wrapped__(tmp_path)
    record = subject.claude_calls.__wrapped__(tmp_path, monkeypatch)
    configure = subject.fake_ritma.__wrapped__(tmp_path, monkeypatch)
    subject.test_max_seconds_stops_claude(tmp_path, repo, record, configure, monkeypatch, capsys)
