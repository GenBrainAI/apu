"""Real-process controls for kill-test observations, including a forced exit race."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import pytest

pytestmark = pytest.mark.skipif(not Path('/proc/self/stat').exists(), reason='Linux proc observation race')

@pytest.fixture
def child():
    proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()

@pytest.mark.parametrize('name', ['test_fix_harness_group', 'test_fix_harness_group_kill'])
def test_exit_between_kill_probe_and_proc_read_is_gone(name, child, monkeypatch):
    module = importlib.import_module(name)
    real_kill = os.kill
    def exit_after_probe(pid, sig):
        assert sig == 0
        if pid == child.pid:
            child.stdin.close()
            child.wait(timeout=10)
        return real_kill(pid, 0)
    monkeypatch.setattr(os, 'kill', exit_after_probe)
    diagnostic_ok = bool(module.alive(child.pid) is False)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_process_observation.py:32'

@pytest.mark.parametrize('name', ['test_fix_harness_group', 'test_fix_harness_group_kill'])
def test_skipped_kill_stays_alive(name, child):
    module = importlib.import_module(name)
    diagnostic_ok = bool(module.alive(child.pid) is True)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_process_observation.py:37'


@pytest.mark.parametrize('name', ['test_fix_harness_group', 'test_fix_harness_group_kill'])
def test_skipped_kill_cannot_pass_polling_deadline(name, child):
    module = importlib.import_module(name)
    diagnostic_ok = bool(module.gone_within([child.pid], 0.1) == [child.pid])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_process_observation.py:43'

@pytest.mark.parametrize('name', ['test_fix_harness_group', 'test_fix_harness_group_kill'])
def test_cleanup_tolerates_exit_after_alive_probe(name, child, monkeypatch, tmp_path):
    module = importlib.import_module(name)
    child._apu_test_root = tmp_path
    request_stop = module.request_stop
    def exit_after_request(root):
        request_stop(root)
        child.stdin.close()
        child.wait(timeout=10)
    def refuse_signal(*args):
        pytest.fail('cooperative cleanup attempted a signal')
    monkeypatch.setattr(module, 'request_stop', exit_after_request)
    with monkeypatch.context() as cleanup_patch:
        cleanup_patch.setattr(os, 'kill', refuse_signal)
        cleanup_patch.setattr(os, 'killpg', refuse_signal)
        module.cleanup(child, child.pid)
    assert (tmp_path / 'fixture-stop').read_text() == 'stop'
    diagnostic_ok = bool(child.poll() is not None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_process_observation.py:61'
