"""J16: a user with only a Claude subscription token can run APU.

The rule: a model run uses the API key if one is available, otherwise the subscription. A subscription
user has only CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`), so the claude child must receive it.

- The claude child (claude-code and ritma adapters) gets CLAUDE_CODE_OAUTH_TOKEN from the parent.
- Its value never appears in apu's stdout or stderr, or in any file apu writes under the test dir.
- Known-negative: every other CLAUDE_CODE_* name (CLAUDE_CODE_USE_BEDROCK, CLAUDE_CODE_ENTRYPOINT) and
  CLAUDECODE are still dropped; only the one name is allowlisted.
- With ANTHROPIC_API_KEY also set, both reach the child. That matches the rule: claude itself prefers
  the API key over the OAuth token when both are present.

Only synthetic values are used; the host environment is never recorded.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_run import bare_repo, write_spec
from ritma_fixture import CONFIG

OAUTH = 'sk-ant-oat01-TESTONLY'
API_KEY = 'sk-ant-api03-TESTONLY'
DROPPED = {'CLAUDECODE': '1', 'CLAUDE_CODE_USE_BEDROCK': '1', 'CLAUDE_CODE_ENTRYPOINT': 'cli'}


def files_holding(root: Path, value: str, skip: Path) -> list[str]:
    """Relative paths of files under root (except under skip) whose bytes contain value."""
    found = []
    needle = value.encode()
    for path in root.rglob('*'):
        if path.is_file() and skip not in path.parents and needle in path.read_bytes():
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def run_apu(tmp_path: Path, adapter: str, extra_env: dict[str, str]):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    probe = tmp_path / 'probe'
    probe.mkdir()
    log = probe / 'child.json'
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
    env = {
        'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
        'HOME': str(tmp_path / 'home'),
        'APU_HOME': str(tmp_path / 'registry'),
        'APU_CACHE': str(tmp_path / 'cache'),
        **extra_env,
    }
    result = subprocess.run([sys.executable, '-m', 'apu', 'run', str(spec), '--prompt', 'hi',
                             '--workdir', str(tmp_path / 'work')], env=env, text=True, capture_output=True)
    return result, json.loads(log.read_text()) if log.exists() else {}, probe


@pytest.mark.parametrize('adapter', ['claude-code', 'ritma'])
def test_subscription_token_reaches_the_claude_child_and_is_never_printed(tmp_path, adapter):
    result, seen, probe = run_apu(tmp_path, adapter, {'CLAUDE_CODE_OAUTH_TOKEN': OAUTH, **DROPPED})
    diagnostic_ok = bool(result.returncode == 0 and 'environment recorded' in result.stdout)
    assert diagnostic_ok, 'diagnostic check failed: apu run did not answer'
    diagnostic_ok = bool(seen.get('CLAUDE_CODE_OAUTH_TOKEN') == OAUTH)
    assert diagnostic_ok, 'diagnostic check failed: CLAUDE_CODE_OAUTH_TOKEN did not reach the claude child'
    # Known-negative: the allowlist is one name; other CLAUDE_CODE_* and CLAUDECODE are still dropped.
    leaked = sorted(name for name in DROPPED if name in seen)
    assert leaked == [], f'parent session variables reached the child: {leaked}'
    printed = bool(OAUTH in result.stdout or OAUTH in result.stderr)
    assert not printed, 'diagnostic check failed: apu printed the subscription token value'
    holders = files_holding(tmp_path, OAUTH, probe)
    assert holders == [], f'files holding the subscription token value: {holders}'
    # Control: the scan does find the value where it is planted (the fake's own record).
    diagnostic_ok = bool(files_holding(probe, OAUTH, tmp_path / 'none') == ['child.json'])
    assert diagnostic_ok, 'diagnostic check failed: the value scan cannot find a planted value'


@pytest.mark.parametrize('adapter', ['claude-code', 'ritma'])
def test_api_key_and_subscription_token_both_reach_the_child(tmp_path, adapter):
    # claude prefers ANTHROPIC_API_KEY when both are set: the API key if available, else the subscription.
    result, seen, probe = run_apu(tmp_path, adapter, {'CLAUDE_CODE_OAUTH_TOKEN': OAUTH, 'ANTHROPIC_API_KEY': API_KEY})
    diagnostic_ok = bool(result.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: apu run did not answer'
    diagnostic_ok = bool(seen.get('ANTHROPIC_API_KEY') == API_KEY and seen.get('CLAUDE_CODE_OAUTH_TOKEN') == OAUTH)
    assert diagnostic_ok, 'diagnostic check failed: both credentials should reach the claude child'
    for value in (OAUTH, API_KEY):
        printed = bool(value in result.stdout or value in result.stderr)
        assert not printed, 'diagnostic check failed: apu printed a credential value'
        holders = files_holding(tmp_path, value, probe)
        assert holders == [], f'files holding a credential value: {holders}'
