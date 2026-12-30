"""Claude key handling in the APU harness, as v1 documents it (README: secrets are not resolved in v1).

- A claude-code run that names ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in secrets[i] is refused by
  name. The refusal path never reads the value, and the test checks that no secret value is printed.
  The check is the real refusal path: the guard fails the test if claude is started (subprocess.run or
  Popen), and the value check fails if a refusal printed the value (verified with a mutant copy).
- Characterization (documented v1 behaviour, not a change): ANTHROPIC_* variables in the parent
  environment reach the claude child. The harness drops only CLAUDE_CODE_* (except CLAUDE_CODE_OAUTH_TOKEN)
  and CLAUDECODE.
- Output note: with pytest -l, a failing refusal test prints its locals. They hold only the sentinel.

APU_CACHE is set to tmp_path/cache and APU_HARNESS_GROUP_FILE is cleared, so nothing is written outside tmp_path.
"""
import os
import signal
import sys

import pytest

from apu import cli, harness
from test_run import two_repos, write_spec  # noqa: F401  (fixtures and helpers shared with test_run)

SENTINEL = 'APU-SENTINEL-do-not-print-0001'
KEY_NAMES = ['ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN']


@pytest.fixture(autouse=True)
def isolated_cache_and_group_file(tmp_path, monkeypatch):
    monkeypatch.setenv('APU_CACHE', str(tmp_path / 'cache'))
    monkeypatch.delenv('APU_HARNESS_GROUP_FILE', raising=False)


@pytest.fixture
def no_claude_started(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('claude must not be started')
    monkeypatch.setattr(harness.subprocess, 'run', forbidden)
    monkeypatch.setattr(harness.subprocess, 'Popen', forbidden)


@pytest.fixture
def restored_signal_handlers():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize('key_name', KEY_NAMES)
def test_refusal_names_the_secret_entry_and_prints_no_value(
        tmp_path, two_repos, monkeypatch, capsys, no_claude_started, restored_signal_handlers, key_name):
    monkeypatch.setenv(key_name, SENTINEL)
    spec = write_spec(tmp_path, two_repos, secrets=[
        {'name': 'GITHUB_TOKEN', 'ref': 'secret://gcp/gh'},
        {'name': key_name, 'ref': 'secret://gcp/key'},
    ])
    assert cli.main(['run', str(spec), '--harness', 'claude-code', '--prompt', 'hi']) == 1
    captured = capsys.readouterr()
    text = captured.out + captured.err
    names_entry = bool(f'secrets[1] ({key_name}): harness claude-code needs it' in captured.err)
    assert names_entry, 'diagnostic check failed: refusal does not name secrets[1]'
    value_absent = bool(SENTINEL not in text)
    assert value_absent, 'diagnostic check failed: the refusal printed the secret value'


def test_parent_environment_key_reaches_the_claude_child_as_documented(tmp_path, monkeypatch):
    # Characterization of documented v1 behaviour (README: ANTHROPIC_* variables are preserved).
    # It pins the current behaviour; it does not claim a change.
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    seen = tmp_path / 'child-env.txt'
    claude = bindir / 'claude'
    claude.write_text(
        f'#!{sys.executable}\nimport os\n'
        f'open({str(seen)!r}, "w").write(os.environ.get("ANTHROPIC_API_KEY", "<unset>"))\n'
        'import json\nprint(json.dumps({"result": "ok", "is_error": False}))\n'
    )
    claude.chmod(0o755)
    monkeypatch.setenv('PATH', str(bindir) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('ANTHROPIC_API_KEY', SENTINEL)
    mcp_config = tmp_path / 'mcp.json'
    mcp_config.write_text('{"mcpServers": {}}')
    answer = harness.ClaudeCodeHarness().run('hi', tmp_path, {}, mcp_config)
    answered = bool(answer == 'ok')
    assert answered, 'diagnostic check failed: the claude child did not answer'
    key_reached_child = bool(seen.read_text() == SENTINEL)
    assert key_reached_child, 'diagnostic check failed: ANTHROPIC_API_KEY from the parent did not reach the child'
