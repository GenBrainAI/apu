"""Malformed encoding is refused without disclosing input or reaching execution."""
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from apu import cli
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize('command', [['validate'], ['fetch'], ['run']])
@pytest.mark.parametrize('prefix', [b'name: bad', b'# ' + b'x' * 9000 + b'\nname: bad', 'name: café'.encode()])
def test_invalid_utf8_cli(tmp_path, command, prefix):
    path = tmp_path / 'invalid.yaml'
    path.write_bytes(prefix + b'\xff\n')
    args = [sys.executable, '-m', 'apu', *command, str(path)]
    if command == ['run']:
        args += ['--prompt', 'hi']
    with quiet_start():
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,  # launch: this interpreter running apu (sys.executable -m apu)
                                env=QuietEnv(os.environ, APU_HOME=str(tmp_path / 'home')))
    result = quiet(result)
    assert result.returncode == 1
    diagnostic_ok = bool(result.stdout == '')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:26'
    diagnostic_ok = bool(result.stderr.splitlines()[0] == f'{path}: invalid UTF-8 at byte offset {len(prefix)}')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:27'
    diagnostic_ok = bool('Traceback' not in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:28'
    diagnostic_ok = bool('UnicodeDecodeError' not in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:29'
    diagnostic_ok = bool(prefix.decode() not in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:30'


@pytest.mark.parametrize('command', ['fetch', 'run'])
def test_encoding_refused_before_execution_with_positive_control(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setenv('APU_HOME', str(tmp_path / 'home'))
    path = tmp_path / 'invalid.yaml'
    path.write_bytes(b'name: bad\xff\n')
    calls = []

    def boundary(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('execution boundary reached')

    if command == 'fetch':
        monkeypatch.setattr(cli, 'fetch', boundary)
    else:
        monkeypatch.setattr(importlib.import_module('apu.run'), 'run', boundary)
    suffix = ['--prompt', 'hi'] if command == 'run' else []
    assert cli.main([command, str(path), *suffix]) == 1
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:50'
    diagnostic_ok = bool('invalid UTF-8 at byte offset 9' in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_encoding.py:51'
    with pytest.raises(RuntimeError, match='execution boundary reached'):
        cli.main([command, str(ROOT / 'examples/maintainer.yaml'), *suffix])
    assert len(calls) == 1
