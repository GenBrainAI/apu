"""Inert platform/ID boundary probes; no process is started or signalled."""
import builtins
from pathlib import Path
from types import SimpleNamespace

import pytest
import harness_deadline_fixture as subject


def windows_module(source):
    original = builtins.__import__
    def importing(name, *args, **kwargs):
        if name == 'sys': return SimpleNamespace(platform='win32')
        if name == 'signal': return SimpleNamespace()  # Windows has no SIGKILL
        return original(name, *args, **kwargs)
    namespace = {'__builtins__': {**vars(builtins), '__import__': importing}}
    exec(compile(source, 'cleanup-platform-probe', 'exec'), namespace)
    marks = namespace.get('pytestmark', [])
    marks = marks if isinstance(marks, list) else [marks]
    if any(m.name == 'skipif' and m.args[0] for m in marks):
        return 'skipped'
    namespace['process']([])  # pytest would reach this helper in two tests
    return 'executed'


def test_cleanup_module_skips_when_sigkill_is_absent():
    path = Path(__file__).with_name('test_deadline_cleanup_ownership.py')
    source = path.read_text()
    assert windows_module(source) == 'skipped'
    # The instrument must still detect the same omission, not hide AttributeError.
    unmarked = '\n'.join(line for line in source.splitlines() if not line.startswith('pytestmark ='))
    with pytest.raises(AttributeError, match='SIGKILL'):
        windows_module(unmarked)


@pytest.mark.parametrize('ids', [[41001, 0], [41001, -1], [41001, True],
    [41001, '41002'], [41001, 41001], [0, 41002], [-1, 41002], [False, 41002]])
def test_invalid_ids_are_refused_before_any_probe(tmp_path, monkeypatch, ids):
    calls = []
    def absent(pid, sig):
        calls.append(('kill', pid, sig))
        raise ProcessLookupError()
    monkeypatch.setattr(subject, 'os', SimpleNamespace(
        waitpid=lambda pid, flags: calls.append(('waitpid', pid, flags)),
        kill=absent, WNOHANG=1))
    scene = subject.Scene(tmp_path)
    scene.ids = ids
    scene.deadline_fired.set()
    with pytest.raises(AssertionError, match='invalid fixture'):
        scene.assert_clean()
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'invalid IDs reached a process API'


def test_valid_distinct_ids_are_observed_and_retired(tmp_path, monkeypatch):
    calls = []
    def absent(pid, sig): raise ProcessLookupError()
    monkeypatch.setattr(subject, 'os', SimpleNamespace(
        waitpid=lambda pid, flags: calls.append(pid), kill=absent, WNOHANG=1))
    scene = subject.Scene(tmp_path)
    scene.ids = [41001, 41002]
    scene.deadline_fired.set()
    scene.assert_clean()
    diagnostic_ok = bool(calls == [41001, 41002])
    assert diagnostic_ok
    assert scene.ids == []
