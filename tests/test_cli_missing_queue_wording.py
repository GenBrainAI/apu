"""The owner asking for a queue it does not have is told so; a worker identity keeps the missing grant.

Real-user e2e 2026-12-23: `apu result nosuch:1` and `apu worker start --queue nosuch` told the owner
"missing grant: view on nosuch for owner" (exit 4). The owner now reads "no queue named nosuch",
`try: apu queue list`, exit 3 (a named thing does not exist). A non-owner keeps the missing grant, so
queue names cannot be probed with a worker credential. The rule lives in the pinned APUQ's CLI.
"""
import os
import socket
import sys
import unittest
from pathlib import Path

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX only: APUQ CLI imports grp")

import pytest

from daemon_teardown import stop_server
from quiet_env import QuietEnv
from test_cli_alias import run_cli  # the census-listed env start

NOT_FOUND, AUTH = 3, 4


@pytest.fixture
def server(tmp_path, monkeypatch):
    env = QuietEnv(PATH=str(Path(sys.executable).parent) + ':' + os.defpath,
                   LANG='C.UTF-8', HOME=str(tmp_path), APUQ_HOME=str(tmp_path / 'apuq'),
                   APU_TOKEN_FILE=str(tmp_path / 'owner.tok'), TMPDIR=str(tmp_path))
    for name in ('HOME', 'APUQ_HOME', 'APU_TOKEN_FILE'):
        monkeypatch.setenv(name, env[name])
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    started = bool(run_cli(env, 'server', 'start', '--detach', '--port', str(port)).returncode == 0)
    assert started, 'the fixture server did not start'
    try:
        created = bool(run_cli(env, 'queue', 'create', 'demo').returncode == 0)
        assert created, 'the fixture queue was not created'
        from apuq.cli import client
        client.issue_worker('demo', 'demo-w1')
        work = tmp_path / 'work'
        work.mkdir()
        (work / 'agent.yaml').write_text('name: work\nmodel:\n  provider: anthropic\n  id: claude-opus-5-5\n'
                                         'harness:\n  name: claude-code\nrepos:\n- url: https://example.invalid/r.git\n')
        yield env, work
    finally:
        stop_server(lambda *a: run_cli(env, *a), tmp_path)


def owner_commands(work):
    return [('result', 'nosuch:1'), ('worker', 'start', '--queue', 'nosuch', '--agent', str(work / 'agent.yaml'))]


@pytest.mark.parametrize('which', [0, 1], ids=['result', 'worker-start'])
def test_owner_is_told_the_queue_does_not_exist(server, which):
    env, work = server
    done = run_cli(env, *owner_commands(work)[which])
    not_found = bool(done.returncode == NOT_FOUND)
    assert not_found, 'the owner did not get the not-found exit code'
    named = bool('because: no queue named nosuch\n' in done.stderr and 'try: apu queue list' in done.stderr)
    assert named, 'the owner was not told the queue does not exist'
    no_grant_text = bool('missing grant' not in done.stderr)
    assert no_grant_text, 'the owner still reads a missing grant'


def test_known_negative_a_worker_identity_keeps_the_missing_grant(server):
    env, work = server
    done = run_cli(env, 'result', 'nosuch:1', '--identity', 'demo-w1')
    refused = bool(done.returncode == AUTH and 'missing grant: view on nosuch for demo-w1' in done.stderr)
    assert refused, 'the worker no longer gets the missing grant'
    blind = bool('no queue named' not in done.stderr)
    assert blind, 'the worker was told whether the queue exists'
