"""CSO change on J16: a codex or cursor child never gets the Claude credentials.

The README tells a subscription user to export CLAUDE_CODE_OAUTH_TOKEN. Before this fix the codex and cursor
harnesses passed the whole parent environment, so a non-Claude CLI also received that token, and
ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN. Their own login variables must still pass:
codex OPENAI_API_KEY, OPENAI_BASE_URL, CODEX_HOME; cursor CURSOR_API_KEY, CURSOR_AUTH_TOKEN, CURSOR_DATA_DIR
(apu's cursor code reads none itself; these are what cursor-agent logs in with, as Ritma's runtime lists them).

The fakes record variable names only. The test then checks no Claude credential value appears in apu's
output or in any file under the test dir. Only synthetic values are used.
"""
import json
import os
import sys
from pathlib import Path

import pytest

from apu import cli
import test_codex_harness as codex_t
import test_cursor_harness as cursor_t

CLAUDE = {'CLAUDE_CODE_OAUTH_TOKEN': 'sk-ant-oat01-TESTONLY', 'ANTHROPIC_API_KEY': 'sk-ant-api03-TESTONLY',
          'ANTHROPIC_AUTH_TOKEN': 'synthetic-anthropic-auth-TESTONLY'}
OWN = {'codex': {'OPENAI_API_KEY': 'synthetic-openai', 'OPENAI_BASE_URL': 'https://example.invalid/v1',
                 'CODEX_HOME': '/nonexistent/codex-home'},
       'cursor': {'CURSOR_API_KEY': 'synthetic-cursor', 'CURSOR_AUTH_TOKEN': 'synthetic-cursor-auth',
                  'CURSOR_DATA_DIR': '/nonexistent/cursor-data'}}
MODULES = {'codex': codex_t, 'cursor': cursor_t}
pytestmark = codex_t.pytestmark


def files_holding(root: Path, value: str) -> list[str]:
    needle = value.encode()
    return sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and needle in p.read_bytes())


def install_fake(tmp_path, monkeypatch, cli_name):
    """The harness tests' own fake CLI on PATH (as their fake_codex / fake_cursor fixtures do)."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    exe = bin_dir / ('codex' if cli_name == 'codex' else 'cursor-agent')
    fake = MODULES[cli_name].FAKE
    exe.write_text(fake.format(python=sys.executable) if cli_name == 'codex' else fake.replace('{python}', sys.executable))
    exe.chmod(0o755)
    record = tmp_path / f'{cli_name}-call.json'
    monkeypatch.setenv('PATH', f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv('FAKE_CODEX_RECORD' if cli_name == 'codex' else 'FAKE_CURSOR_RECORD', str(record))
    return record


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('APU_CACHE', str(tmp_path / 'cache'))


@pytest.mark.parametrize('cli_name', ['codex', 'cursor'])
def test_foreign_cli_gets_its_own_login_and_no_claude_credential(tmp_path, monkeypatch, capsys, cli_name):
    module = MODULES[cli_name]
    record = install_fake(tmp_path, monkeypatch, cli_name)
    for name, value in {**CLAUDE, **OWN[cli_name]}.items():
        monkeypatch.setenv(name, value)
    spec = module.write_spec(tmp_path)
    code = cli.main(['run', str(spec), '--prompt', 'list your repos', '--workdir', str(tmp_path / 'work')])
    shown = capsys.readouterr()
    diagnostic_ok = bool(code == 0)
    assert diagnostic_ok, f'diagnostic check failed: apu run --harness {cli_name} did not answer'
    names = set(json.loads(record.read_text())['env'])
    reached = sorted(set(CLAUDE) & names)
    assert reached == [], f'Claude credentials reached the {cli_name} child: {reached}'
    missing = sorted(set(OWN[cli_name]) - names)
    assert missing == [], f'{cli_name} login variables did not pass: {missing}'
    for value in CLAUDE.values():
        printed = bool(value in shown.out or value in shown.err)
        assert not printed, 'diagnostic check failed: apu printed a Claude credential value'
        holders = files_holding(tmp_path, value)
        assert holders == [], f'files holding a Claude credential value: {holders}'
