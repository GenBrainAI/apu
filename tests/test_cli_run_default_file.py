"""A-T8 G03: default FILE and missing FILE never resolves as NAME."""
import pytest

from apu.cli import main
from test_run import bare_repo


def test_default_run_and_validate(tmp_path, monkeypatch, capsys):
    url = bare_repo(tmp_path, 'repo', {'README.md': 'local fixture'})
    monkeypatch.chdir(tmp_path)
    assert main(['init', 'release-notes', '--repo', url, '--harness', 'echo']) == 0
    assert main(['validate']) == 0
    assert main(['run', '--prompt', 'x']) == 0
    diagnostic_ok = bool('repo' in capsys.readouterr().out.splitlines())
    assert diagnostic_ok, 'CLI diagnostic contract must hold'


@pytest.mark.parametrize('verb', ['run', 'validate'])
@pytest.mark.parametrize('path', [None, './nope.yaml', 'nope.yml', 'folder/nope', 'nope.yaml'])
def test_missing_file_exit_3(tmp_path, monkeypatch, capsys, verb, path):
    monkeypatch.chdir(tmp_path)
    def no_registry(*args, **kwargs):
        pytest.fail('missing FILE fell through to registry')
    monkeypatch.setattr('apu.registry.Registry', no_registry)
    args = [verb] + ([] if path is None else [path])
    if verb == 'run':
        args += ['--prompt', 'x']
    assert main(args) == 3
    diagnostic_ok = bool((path or './agent.yaml') in capsys.readouterr().err)
    assert diagnostic_ok, 'CLI diagnostic contract must hold'
