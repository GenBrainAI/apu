"""N6: strip owner references at launch; only a worker credential crosses the pipe."""
import contextlib
import os
from types import SimpleNamespace
import pytest
from apu import workers
from apuq.cli.secrets import Secret
from quiet_env import QuietEnv


def test_owner_reference_excluded_at_worker_launch(monkeypatch, tmp_path):
    owner = Secret('synthetic_owner_' * 4)
    worker = Secret('synthetic_worker_' * 4)
    owner_path = str(tmp_path / 'owner-token')
    monkeypatch.setenv('APU_TOKEN_FILE', owner_path)
    monkeypatch.setenv('N6_SYNTHETIC_OWNER', owner.reveal())
    observed = {}
    monkeypatch.setattr(workers, 'agent_file', lambda _: (tmp_path / 'agent.yaml', {}))
    monkeypatch.setattr(workers, '_owner', lambda: (tmp_path, owner))
    monkeypatch.setattr(workers, '_issue', lambda *a: None)
    monkeypatch.setattr(workers.client, 'call_owner', lambda *a, **kw: {'protocol':'conversation'})
    monkeypatch.setattr(workers.local, 'worker_dir', lambda *a, **kw: tmp_path)
    monkeypatch.setattr(workers.local, 'lifecycle', lambda *a: contextlib.nullcontext())
    monkeypatch.setattr('apuq.cli.secrets.read_token', lambda _: worker)
    monkeypatch.setattr(workers.local, 'read_presence', lambda *a: None if not observed else
        dict(pid=41001, state='running'))
    monkeypatch.setattr(workers.local, 'worker_running', lambda *a: bool(observed))
    class Child:
        pid = 41001
        def __init__(self, args, **kw):
            observed['env'] = QuietEnv(kw.get('env') if kw.get('env') is not None else os.environ)
            observed['args'] = args
            observed['worker_authenticated'] = False
            if '--credential-fd' in args:
                from apu.workercred import read_credential
                # Duplicate: the launcher still owns its end until Popen returns.
                token = read_credential(os.dup(int(args[args.index('--credential-fd') + 1])))
                observed['worker_authenticated'] = token.reveal() == worker.reveal()
        def poll(self): return None
    monkeypatch.setattr(workers.subprocess, 'Popen', Child)
    args = SimpleNamespace(queue='stocks', agent='agent.yaml', count=1, detach=True, idle_timeout=None)
    assert workers.start(args) == 0
    clean = ('APU_TOKEN_FILE' not in observed['env'] and
             all(owner_path not in v and owner.reveal() not in v for v in observed['env'].values()) and
             all(owner_path not in a and owner.reveal() not in a for a in observed['args']))
    assert clean, 'owner credential value and path must be absent at worker exec'
    assert observed['worker_authenticated'], 'the issued identity credential must remain usable'


def test_private_worker_credential_channel(monkeypatch):
    from apu.workercred import credential_pipe, read_credential
    worker = Secret('synthetic_worker_' * 4)
    monkeypatch.setattr('apuq.cli.secrets.read_token', lambda _: worker)
    fd = credential_pipe('stocks-w1')
    token = read_credential(fd)
    diagnostic_ok = bool(token.reveal() == worker.reveal())
    assert diagnostic_ok, 'private pipe must transport the issued worker credential'
    with pytest.raises(OSError): os.fstat(fd)


def test_worker_channel_refuses_plain_file(tmp_path):
    from apu.workercred import read_credential
    from apuq.cli.out import CliError
    path = tmp_path / 'not-a-pipe'
    path.write_text('synthetic_worker_' * 4)
    fd = os.open(path, os.O_RDONLY)
    with pytest.raises(CliError): read_credential(fd)
