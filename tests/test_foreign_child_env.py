"""Actual child processes record synthetic credentials only."""
import json
import os
import sys

import pytest

from apu.cache import _git
from apu.sources import ambient_token
from apu.codex import CodexHarness
from apu.cursor import CursorHarness
from apu.harness import RitmaHarness
from ritma_fixture import CONFIG


@pytest.mark.parametrize('child', ['git', 'gcloud', 'codex', 'cursor-agent', 'ritma'])
def test_non_claude_child_has_no_claude_credentials(tmp_path, monkeypatch, child):
    log = tmp_path / 'env.json'
    binary = tmp_path / child
    output = CONFIG if child == 'ritma' else {'type': 'result', 'result': 'answer'}
    binary.write_text(
        f'#!{sys.executable}\nimport os, sys, json\nfrom pathlib import Path\n'
        f'Path({str(log)!r}).write_text(json.dumps(dict(os.environ)))\n'
        'if "--output-last-message" in sys.argv:\n'
        '    Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text("answer")\n'
        f'print({json.dumps(output)!r})\n'
    )
    binary.chmod(0o755)
    dropped = ['CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY',
               'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_CUSTOM_HEADERS',
               'ANTHROPIC_FOUNDRY_API_KEY', 'ANTHROPIC_FUTURE_AUTH',
               'CLAUDE_CONFIG_DIR', 'CLAUDE_FUTURE_AUTH', 'CLAUDECODE',
               'AWS_BEARER_TOKEN_BEDROCK']
    # Replace the entire environment so the probe never writes host credentials.
    for key in list(os.environ):
        monkeypatch.delenv(key)
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    for key in dropped:
        monkeypatch.setenv(key, 'synthetic-claude-secret')
    controls = {'OPENAI_API_KEY':'synthetic-openai', 'CURSOR_API_KEY':'synthetic-cursor',
                'GOOGLE_APPLICATION_CREDENTIALS':'synthetic-google', 'APU_TEST_MARKER':'present'}
    for key, value in controls.items():
        monkeypatch.setenv(key, value)
    if child == 'git':
        assert _git(['--version']).returncode == 0
    elif child == 'gcloud':
        monkeypatch.setitem(sys.modules, 'google.auth', None)
        diagnostic_ok = bool(ambient_token()[1] == 'gcloud auth print-access-token')
        assert diagnostic_ok, 'gcloud fallback did not run'
    elif child == 'ritma':
        RitmaHarness().prepare({'harness': {'manifest': 'fixture.yaml'}}, tmp_path)
    else:
        config = tmp_path / 'mcp.json'
        config.write_text('{"mcpServers":{}}')
        harness = CodexHarness() if child == 'codex' else CursorHarness()
        assert harness.run('hello', tmp_path, {}, config) == 'answer'
    seen = json.loads(log.read_text())
    assert not set(dropped) & seen.keys()
    assert {key: seen.get(key) for key in controls} == controls
    diagnostic_ok = all(os.environ[key] == 'synthetic-claude-secret' for key in dropped)
    assert diagnostic_ok, 'parent environment was changed'
