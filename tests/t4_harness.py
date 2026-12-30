"""Real T4 CLI journey; credentials and captured output have opaque reprs."""
import contextvars
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from daemon_teardown import attempt, stop_server
from quiet_env import quiet, quiet_start

_CURRENT = contextvars.ContextVar('t4_journey', default=None)


def run(*args, cwd=None):
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'apu.cli', *args],
                                      cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45))
    journey = _CURRENT.get()
    if journey is not None:
        journey.outputs.append(result)
        journey.remember_tokens()
    return result


def ok(value, message):
    assert bool(value), message


def scan_tokens(tokens, outputs, state_paths):
    """True only when no issued token occurs in output or state; keep plaintext out of locals."""
    for token in tokens:
        for output in outputs:
            if token.reveal() in (output.stdout or '') or token.reveal() in (output.stderr or ''):
                return False
        for path in state_paths:
            if token.reveal().encode() in path.read_bytes():
                return False
    return True


def owner_call(path, *, method='GET', body=None):
    from apuq.cli import client
    from apuq.cli.queue import _owner
    directory, token = _owner()
    return client.call_owner(directory, path, token=token, method=method, body=body)


def checks_file(root):
    path = root / 'checks.yaml'
    path.write_text('- check: response exists\n- check: empty response refused\n  known_negative: true\n')
    return path


def add_goal(root, text='T4 echo task'):
    result = run('goal', 'add', 'stocks', text, '--acceptance', str(checks_file(root)), '-q')
    ok(result.returncode == 0 and len(result.stdout.splitlines()) == 1, 'one goal must be queued')
    return result.stdout.strip()


def wait_goals(state, count, seconds=15):
    deadline = time.monotonic() + seconds
    while True:
        result = run('goal', 'list', 'stocks', '--state', state, '-q')
        if result.returncode == 0 and len(result.stdout.splitlines()) == count:
            return result.stdout.splitlines()
        ok(time.monotonic() < deadline, f'{count} goals must reach {state}')
        time.sleep(.1)


def slow_agent(root, agent, monkeypatch):
    stubs = root / 'bin'
    stubs.mkdir(exist_ok=True)
    claude = stubs / 'claude'
    claude.write_text('#!/bin/sh\nsleep 120\n')
    claude.chmod(0o755)
    monkeypatch.setenv('PATH', str(stubs) + ':/usr/bin:/bin')
    slow = root / 'agent-slow.yaml'
    slow.write_text(agent.read_text().replace('harness: {name: echo}', 'harness: {name: claude-code}'))
    return slow


def assert_released(refs):
    actors = set()
    for ref in refs:
        events = owner_call('/goals/' + quote(ref, safe='') + '/log')['log']
        releases = [event for event in events if event.get('event') == 'release']
        ok(len(releases) == 1, 'each stopped claim must have exactly one release event')
        actors.add(releases[0].get('actor'))
    ok(actors == {'stocks-w1', 'stocks-w2'}, 'each stopped worker must release its own claim')


def mixed_store(path):
    """An offline pre-protocol store containing one basic and one conversation goal."""
    import sqlite3
    from apuq import APUQ, SQLiteStore
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = SQLiteStore(str(path))
    try:
        service = APUQ(store)
        service.create_queue('stocks', 'owner', protocol='conversation')
        service.create_conversation('owner', 'stocks', id='t4', objective='fixture', instructions='')
        checks = [{'check': 'negative', 'known_negative': True}]
        service.add_goal('owner', 'stocks', 'conversation task', acceptance=checks, conversation='stocks:t4')
        basic = service.add_goal('owner', 'stocks', 'basic task', acceptance=checks, conversation='stocks:t4')
    finally:
        store.close()
    with sqlite3.connect(path) as db:
        db.execute('UPDATE goals SET conversation=NULL WHERE id=?', (basic.id,))
        db.execute('ALTER TABLE queues DROP COLUMN protocol')


class Journey:
    def __init__(self, root, agent):
        self.root, self.agent = root, agent
        self.outputs, self.tokens, self.controls = [], [], []
        self.closed = False

    def __repr__(self):
        return '<T4 journey>'

    def __iter__(self):
        return iter((self.root, self.agent))

    def remember_tokens(self):
        from apuq.cli.secrets import Secret
        for path in [self.root / 'owner', *sorted(self.root.glob('owner.*'))]:
            if path.is_file() and not path.name.endswith('+apuq-home'):
                token = Secret(path.read_text().strip())
                if token.reveal() and all(token.reveal() != old.reveal() for old in self.tokens):
                    self.tokens.append(token)
                    self.controls.append(token.reveal().encode() in path.read_bytes())

    def close(self):
        if not self.closed:
            # Each stop is tried again when its start fails; the server is then proven gone (status 7),
            # so no daemon outlives the journey (apu #171 CSO N1). run is read at call time.
            try:
                stopped = attempt(lambda *a: run(*a), 'worker', 'stop', '--queue', 'stocks')
            finally:
                self.closed = True
                stop_server(lambda *a: run(*a), self.root)
            ok(stopped is not None and stopped.returncode == 0, 'T4 fixture workers must stop')


@pytest.fixture
def live(tmp_path, monkeypatch, request):
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner'))
    monkeypatch.setenv('APU_CACHE', str(tmp_path / 'cache'))
    (tmp_path / 'state').mkdir(mode=0o700)
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=fixture',
                    '-c', 'user.email=fixture@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'fixture'],
                   check=True, capture_output=True)
    agent = tmp_path / 'agent.yaml'
    agent.write_text('name: t4-worker\nmodel: {provider: echo, id: echo}\nharness: {name: echo}\nrepos:\n  - url: ' + repo.as_uri() + '\n')
    mixed = getattr(request, 'param', None) == 'mixed'
    if mixed:
        mixed_store(tmp_path / 'state' / 'local' / 'apuq.db')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    journey = Journey(tmp_path, agent)
    capture = _CURRENT.set(journey)
    try:
        started = run('server', 'start', '--detach', '--port', str(port))
        from apuq.cli.out import redact
        ok(started.returncode == 0, 'T4 fixture server must start: ' + redact(started.stderr))
        try:
            if mixed:
                ok(owner_call('/queues/stocks').get('protocol') == 'mixed', 'old fixture must migrate to mixed')
            else:
                ok(run('queue', 'create', 'stocks').returncode == 0, 'T4 fixture queue must be created')
            yield journey
        finally:
            journey.close()
    finally:
        _CURRENT.reset(capture)


def start(agent, count=1):
    result = run('worker', 'start', '--queue', 'stocks', '--agent', str(agent),
                 '--count', str(count), '--detach')
    ok(result.returncode == 0, 'detached worker start must succeed')
    return result
