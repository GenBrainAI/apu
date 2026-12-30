"""Cleanup regressions use inert signal recorders and model processes only."""
import json
import signal
import sys
from types import SimpleNamespace

import harness_deadline_fixture as subject
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")


@pytest.fixture
def signals(monkeypatch):
    calls = []
    def no_child(*args):
        raise ChildProcessError()
    monkeypatch.setattr(subject, 'os', SimpleNamespace(
        kill=lambda pid, sig: calls.append(('kill', pid, sig)),
        killpg=lambda pid, sig: calls.append(('killpg', pid, sig)),
        waitpid=no_child, WNOHANG=1, environ={}))
    return calls


def process(calls, live=False):
    return SimpleNamespace(pid=41001, returncode=None if live else -signal.SIGKILL,
        stdout=None, poll=lambda: None if live else -signal.SIGKILL,
        wait=lambda **kw: -signal.SIGKILL,
        kill=lambda: calls.append(('popen-kill', 41001)))


def test_retired_ids_cannot_be_reintroduced_by_marker(tmp_path, monkeypatch, signals):
    ids = [41001, 41002]
    (tmp_path / 'deadline-ready').write_text(json.dumps(ids))
    scene = subject.Scene(tmp_path)
    scene.ids = ids.copy()
    scene.proc = process(signals)
    scene.deadline_fired.set()
    monkeypatch.setattr(subject.Scene, 'gone', staticmethod(lambda pid: True))
    scene.assert_clean()
    scene.stop_owned()
    assert signals == [], 'retired numeric IDs must never be signalled'
    assert scene.ids == [], 'confirmed exits must retire targets'


def test_unowned_marker_is_not_signal_authority(tmp_path, signals):
    (tmp_path / 'deadline-ready').write_text('[51001, 51002]')
    subject.Scene(tmp_path).stop_owned()
    assert signals == [], 'a marker alone is not current process ownership'


def test_failure_cleanup_requests_fixture_exit_without_pid_signals(tmp_path, signals):
    scene = subject.Scene(tmp_path)
    scene.proc = process(signals, live=True)
    (tmp_path / 'deadline-ready').write_text('[51001, 51002]')
    scene.stop_owned()
    assert signals == [], 'failure cleanup must not signal numeric PID identities'
    assert (tmp_path / 'deadline-stop').exists(), 'owned fixture exit must be requested'


def test_teardown_joins_watchdog_before_final_cleanup(tmp_path, monkeypatch, signals):
    steps = []
    class Watchdog:
        def __init__(self, *args): pass
        def start(self): steps.append('start')
        def cancel(self): steps.append('cancel')
        def join(self): steps.append('join')
    monkeypatch.setattr(subject, 'WatchdogTimer', Watchdog)
    monkeypatch.setattr(subject.Scene, 'stop_owned', lambda self: steps.append('cleanup'))
    with subject.observed_deadline(tmp_path, monkeypatch):
        pass
    assert steps == ['start', 'cancel', 'join', 'cleanup']
