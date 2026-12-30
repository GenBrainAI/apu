"""G101 T1 G01 (APU half): `apu server start --detach | status | stop` run APUQ's own handlers (HLD §0, §1).

On cdfa71b `apu server` is exit 2 `invalid choice: 'server'` (apu/cli.py add_subparsers). The child runs with a
QuietEnv inside quiet_start() and its result is quiet(...), so a failure never renders the env or the output."""

from __future__ import annotations

import os
import socket
import subprocess
import sys

import pytest

from daemon_teardown import stop_server
from quiet_env import QuietEnv, quiet, quiet_start

KEEP = ('PATH', 'LANG', 'LC_ALL', 'TMPDIR')


def _run(env, *args):
    with quiet_start():
        return quiet(subprocess.run([sys.executable, '-m', 'apu', *args], env=env, capture_output=True, text=True,
                                    timeout=60, stdin=subprocess.DEVNULL))


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock and token-file rules')
def test_apu_server_start_status(tmp_path):
    env = QuietEnv({k: os.environ[k] for k in KEEP if k in os.environ})
    env.update(HOME=str(tmp_path), APUQ_HOME=str(tmp_path / 'apuq'), APU_TOKEN_FILE=str(tmp_path / 'owner.tok'))
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    started = _run(env, 'server', 'start', '--detach', '--port', str(port))
    try:
        assert started.returncode == 0, 'apu server start --detach did not exit 0'
        status = _run(env, 'server', 'status')
        assert status.returncode == 0, 'apu server status did not exit 0'
        names_url = f'http://127.0.0.1:{port}' in status.stdout
        names_owner = 'identity: owner' in status.stdout.splitlines()
        assert names_url and names_owner, 'apu server status does not name the URL and the owner'
    finally:
        stop_server(lambda *a: _run(env, *a), tmp_path)
    after = _run(env, 'server', 'status')
    assert after.returncode == 7, 'apu server status after stop did not exit 7'
    names_start = 'try: apu server start' in after.stderr.splitlines()
    assert names_start, 'the try: line does not name apu server start'


@pytest.mark.parametrize("shape", ["port", "root", "noun", "extra"])
def test_parse_refusal_never_echoes_operand(shape, monkeypatch, capsys):
    from apu.cli import main
    from apuq.cli import tree

    marker = "synthetic_" + "x" * 64
    argv = {
        "port": ["server", "start", "--port", marker],
        "root": [marker],
        "noun": ["server", marker],
        "extra": ["server", "status", marker],
    }[shape]
    reached = []
    monkeypatch.setattr(tree, "dispatch", lambda args: reached.append(True))
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    echoed = marker in captured.out or marker in captured.err
    assert not echoed, "parse refusal echoed an operand"
    assert not reached, "parse refusal reached dispatch"


def test_reset_owner_abbreviation_refused_before_dispatch(monkeypatch, capsys):
    from apu.cli import main
    from apuq.cli import tree

    reached = []
    monkeypatch.setattr(tree, "dispatch", lambda args: reached.append(args.reset_owner) or 0)
    # Positive control: the exact flag still reaches the same command handler.
    assert main(["server", "start", "--reset-owner"]) == 0
    assert reached == [True]
    reached.clear()
    with pytest.raises(SystemExit) as stopped:
        main(["server", "start", "--res"])
    assert stopped.value.code == 2
    assert not reached, "abbreviated reset flag reached dispatch"
    capsys.readouterr()
