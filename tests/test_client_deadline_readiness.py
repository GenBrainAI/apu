"""Deterministic slow-start models and real client timeout acceptance."""
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
import test_codex_harness as codex
import test_cursor_harness as cursor

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX client harnesses')
CASES = [
    (codex.fake_codex, codex.test_max_seconds_stops_codex_and_everything_it_started),
    (cursor.fake_cursor, cursor.test_max_seconds_stops_cursor_and_everything_it_started),
]


@pytest.mark.parametrize('fixture,case', CASES, ids=['codex', 'cursor'])
def test_model_deadline_waits_for_child_entry(tmp_path, monkeypatch, fixture, case):
    record = fixture.__wrapped__(tmp_path, monkeypatch)
    state = {'ready': False, 'dead': False}
    calls = []
    def publish():
        if not state['dead']:
            Path(str(record) + '.child').write_text('41002')
            Path(str(record) + '.ready').write_text('41002')
            state['ready'] = True
    class Output(io.BytesIO):
        def read(self, size=-1):
            publish()
            return super().read(size)
    class Process:
        pid = 41001
        returncode = None
        stdout = Output()
        def poll(self): return -signal.SIGKILL if state['dead'] else None
        def wait(self, **kw): return self.poll()
    def killpg(pid, sig):
        calls.append((pid, sig, state['ready']))
        state['dead'] = True
    def kill(pid, sig):
        calls.append((pid, sig, state['ready']))
        if sig == 0 and state['dead']:
            raise ProcessLookupError()
    def no_child(*args): raise ChildProcessError()
    class ImmediateTimer:
        def __init__(self, interval, function): self.function = function
        def start(self): self.function()
        def cancel(self): pass
    class InertWatchdog:
        def __init__(self, *args): pass
        def start(self): pass
        def cancel(self): pass
        def join(self): pass
    # No process is launched and every signal API used by this journey is inert.
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: Process())
    monkeypatch.setattr(os, 'kill', kill)
    monkeypatch.setattr(os, 'killpg', killpg)
    monkeypatch.setattr(os, 'waitpid', no_child)
    monkeypatch.setattr(threading, 'Timer', ImmediateTimer)
    monkeypatch.setattr(codex.time, 'sleep', lambda duration: publish())
    helper = sys.modules.get('client_deadline_fixture')
    if helper is not None:
        monkeypatch.setattr(helper, 'WatchdogTimer', InertWatchdog)
    case(tmp_path, record, monkeypatch)
    terminating = [c for c in calls if c[1] != 0]
    assert terminating and all(c[2] for c in terminating), 'deadline fired before child readiness'


@pytest.mark.parametrize('fixture,case', CASES, ids=['codex', 'cursor'])
def test_live_client_deadline(tmp_path, monkeypatch, fixture, case):
    record = fixture.__wrapped__(tmp_path, monkeypatch)
    case(tmp_path, record, monkeypatch)
