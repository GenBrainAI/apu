"""A-T8 G01/G02: scaffold and refusal contracts."""
import io

import pytest
import yaml

from apu.cli import main
from test_run import bare_repo


def test_init_writes_three_files_validate_passes(tmp_path, monkeypatch):
    url = bare_repo(tmp_path, 'repo', {'README.md': 'fixture'})
    monkeypatch.chdir(tmp_path)
    assert main(['init', 'release-notes', '--repo', url, '--harness', 'echo']) == 0
    assert (tmp_path / 'TASK.md').read_text().strip()
    checks = yaml.safe_load((tmp_path / 'checks.yaml').read_text())
    assert len(checks) == 2
    assert sum(c.get('known_negative', False) is True for c in checks) == 1
    assert all(isinstance(c['check'], str) and c['check'].strip() for c in checks)
    spec = yaml.safe_load((tmp_path / 'agent.yaml').read_text())
    assert spec['name'] == 'release-notes'
    assert spec['repos'][0]['url'] == url
    assert spec['harness']['name'] == 'echo'
    assert main(['validate']) == 0


def test_second_init_exit_5(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    url = bare_repo(tmp_path, 'repo', {'README.md': 'fixture'})
    args = ['init', 'release-notes', '--repo', url]
    assert main(args) == 0
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert main(args) == 5
    diagnostic_ok = bool('agent.yaml' in capsys.readouterr().err)
    assert diagnostic_ok, 'CLI diagnostic contract must hold'
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


def test_non_tty_no_repo_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    assert main(['init', 'x']) == 2
    diagnostic_ok = bool('--repo' in capsys.readouterr().err)
    assert diagnostic_ok, 'CLI diagnostic contract must hold'
    assert not list(tmp_path.iterdir())


def test_existing_task_file_is_preserved(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'TASK.md').write_text('existing task')
    assert main(['init', 'x', '--repo', 'https://example.invalid/repo.git']) == 5
    diagnostic_ok = bool('TASK.md' in capsys.readouterr().err)
    assert diagnostic_ok, 'CLI diagnostic contract must hold'
    assert (tmp_path / 'TASK.md').read_text() == 'existing task'
    assert not (tmp_path / 'agent.yaml').exists()
    assert not (tmp_path / 'checks.yaml').exists()


def test_invalid_descriptor_does_not_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(['init', '../invalid', '--repo', 'https://example.invalid/repo.git']) == 2
    assert not list(tmp_path.iterdir())


def test_init_defaults_name_to_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(['init', '--repo', 'https://example.invalid/repo.git']) == 0
    assert yaml.safe_load((tmp_path / 'agent.yaml').read_text())['name'] == tmp_path.name


# review on cbc27004: BLOCKING-1 https://host\TOKEN@ (git/curl netloc) and NIT-1 https:/\TOKEN@ (WHATWG).
@pytest.mark.parametrize('prefix,message', [
    ('https://', 'repos[0].url: must not carry a user or token'),
    ('https://host\\', 'repos[0].url: must not carry a user or token'),
    ('https:/\\', 'repos[0].url: '),
])
def test_init_repo_https_userinfo_exit_2_not_echoed(tmp_path, monkeypatch, capsys, prefix, message):
    """task-41c95d72: init --repo refuses userinfo in an https URL, writes nothing, never echoes it."""
    monkeypatch.chdir(tmp_path)
    planted = 'Zq7' + 'Wx9' + 'Lp4' + 'Mn2'
    diagnostic_ok = bool(main(['init', 'x', '--repo', prefix + planted + '@host/r']) == 2)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_cli_init.py:81'
    out = capsys.readouterr()
    diagnostic_ok = bool(message in out.err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_cli_init.py:83'
    diagnostic_ok = bool(planted not in out.err + out.out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_cli_init.py:84'
    assert not list(tmp_path.iterdir())
