"""Exercise the real CLI and a fake Claude with only synthetic environment values."""
import json
import os
import subprocess
import sys

import pytest

from test_run import bare_repo, write_spec
from ritma_fixture import CONFIG


@pytest.mark.parametrize('adapter', ['claude-code', 'ritma'])
def test_harness_child_drops_only_parent_claude_session_environment(tmp_path, adapter):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    log = tmp_path / 'child.json'
    claude = bindir / 'claude'
    claude.write_text(
        f'#!{sys.executable}\nimport json, os\n'
        f'with open({str(log)!r}, "w") as f: json.dump(dict(os.environ), f)\n'
        'print(json.dumps({"result": "environment recorded", "is_error": False}))\n'
    )
    claude.chmod(0o755)
    builder = bindir / 'ritma'
    builder.write_text(f'#!{sys.executable}\nprint({json.dumps(CONFIG)!r})\n')
    builder.chmod(0o755)
    url = bare_repo(tmp_path, 'repo', {'README.md': 'local fixture'})
    harness = {'name': adapter}
    if adapter == 'ritma':
        harness['manifest'] = 'fixture.yaml'
    spec = write_spec(tmp_path, [{'url': url}], harness=harness)
    # Do not record the host environment: pass only this synthetic fixture to APU.
    keep = {
        'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
        'HOME': str(tmp_path / 'home'),
        'APU_HOME': str(tmp_path / 'registry'),
        'APU_CACHE': str(tmp_path / 'cache'),
        'ANTHROPIC_BASE_URL': 'https://example.invalid',
        'ANTHROPIC_API_KEY': 'synthetic-test-value',
        'APU_TEST_MARKER': 'keep-me',
        'CLAUDECODE_EXTRA': 'keep-near-match',
        'CLAUDE_CODE': 'keep-without-trailing-underscore',
        'claude_code_lowercase': 'keep-case-sensitive',
        # The subscription token is the one CLAUDE_CODE_* name kept (J16, tests/test_subscription_token.py).
        'CLAUDE_CODE_OAUTH_TOKEN': 'synthetic-test-value',
    }
    drop = {'CLAUDECODE': '1', 'CLAUDE_CODE_ENTRYPOINT': 'cli',
            'CLAUDE_CODE_CUSTOM': 'parent-session', 'CLAUDE_CODE_USE_BEDROCK': '1'}
    env = {**keep, **drop}
    result = subprocess.run([sys.executable, '-m', 'apu', 'run', str(spec), '--prompt', 'hi'],
                            env=env, text=True, capture_output=True)
    diagnostic_ok = bool(result.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_harness_env.py:51'
    diagnostic_ok = bool('environment recorded' in result.stdout)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_harness_env.py:52'
    child = json.loads(log.read_text())
    diagnostic_ok = bool(all(key not in child for key in drop))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_harness_env.py:56'
    diagnostic_ok = bool({key: child.get(key) for key in keep} == keep)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_harness_env.py:55'
