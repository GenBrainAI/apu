"""A worker retains the local failure and prints a usable limit diagnostic."""
from pathlib import Path
from types import SimpleNamespace
import os
import pytest
from apu import workerproc, work, workers


@pytest.mark.parametrize('reason,code', [('limit',6), ('harness_error',1), ('timeout',1), ('stopped',130)])
def test_worker_failure_presence_and_exit(monkeypatch, tmp_path, capsys, reason, code):
    records = []
    reset = '2030-01-01T00:00:00Z' if reason == 'limit' else None
    monkeypatch.setattr(workerproc.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(workers, 'agent_file', lambda _: (tmp_path / 'agent.yaml', {}))
    monkeypatch.setattr(workerproc.local, 'worker_dir', lambda *a, **kw: tmp_path)
    monkeypatch.setattr(workerproc.local, 'take_lock', lambda *a: os.open(tmp_path / 'lock', os.O_CREAT|os.O_RDWR, 0o600))
    monkeypatch.setattr(workerproc.local, 'process_start', lambda _: 'start')
    monkeypatch.setattr(workerproc.local, 'write_presence', lambda q,n,r: records.append(dict(r)))
    monkeypatch.setattr(workerproc.client, 'resolve_target', lambda: 'http://127.0.0.1:1')
    monkeypatch.setattr(workerproc, 'read_credential', lambda _: None)
    monkeypatch.setattr(workerproc, 'QueueClient', lambda *a, **kw: SimpleNamespace(origin='http://127.0.0.1:1', queue_path='/queues/q'))
    def fail(*a): raise work.ExecutionRefused('local-canary-excerpt', reason, reset)
    monkeypatch.setattr(workerproc, 'work', fail)
    assert workerproc.main(['--queue','q','--identity','q-w1','--agent','agent.yaml','--credential-fd','3']) == code
    err = capsys.readouterr().err
    diagnostic_ok = bool('because: local-canary-excerpt' in err)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    assert records[-1]['state'] == ('stopped' if reason == 'stopped' else 'failed')
    assert records[-1]['exit_code'] == code
    assert records[-1]['last_error'] == dict(reason_code=reason, message='local-canary-excerpt', retry_after=reset)
    if reason == 'limit':
        diagnostic_ok = bool('retry_after=' + reset in err and '; run this after then' in err)
        assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_worker_parent_timeout_record_matches_release(monkeypatch, tmp_path, capsys):
    """A parent-side timeout is #166's WorkError; the local record names the code its release carried."""
    records = []
    monkeypatch.setattr(workerproc.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(workers, 'agent_file', lambda _: (tmp_path / 'agent.yaml', {}))
    monkeypatch.setattr(workerproc.local, 'worker_dir', lambda *a, **kw: tmp_path)
    monkeypatch.setattr(workerproc.local, 'take_lock', lambda *a: os.open(tmp_path / 'lock', os.O_CREAT|os.O_RDWR, 0o600))
    monkeypatch.setattr(workerproc.local, 'process_start', lambda _: 'start')
    monkeypatch.setattr(workerproc.local, 'write_presence', lambda q,n,r: records.append(dict(r)))
    monkeypatch.setattr(workerproc.client, 'resolve_target', lambda: 'http://127.0.0.1:1')
    monkeypatch.setattr(workerproc, 'read_credential', lambda _: None)
    monkeypatch.setattr(workerproc, 'QueueClient', lambda *a, **kw: SimpleNamespace(origin='http://127.0.0.1:1', queue_path='/queues/q'))
    error = work.WorkError('task execution timed out')
    def fail(*a): raise error
    monkeypatch.setattr(workerproc, 'work', fail)
    assert workerproc.main(['--queue','q','--identity','q-w1','--agent','agent.yaml','--credential-fd','3']) == 1
    assert work._release_reason(error)[1] == 'timeout'
    assert records[-1]['last_error']['reason_code'] == 'timeout'
