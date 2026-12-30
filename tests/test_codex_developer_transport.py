"""Ritma rules retain the Codex developer tier; invalid argv never launches."""
import json
import os
import sys
from pathlib import Path

import pytest

from apu.harness import HarnessError
from apu.ritma_targets import RitmaCodex


pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX executable stub')


@pytest.mark.parametrize('system,refused', [
    ('developer marker 雪', False), ('bad\x00value', True), ('S' * 140000, True),
    ('雪' * 12000, True), ('\n' * 12000, True),
    ('S' * 16358, False), ('S' * 16359, True),
], ids=['developer', 'nul', 'large', 'unicode', 'escaped', 'limit', 'over-limit'])
def test_developer_tier_or_named_refusal(tmp_path, monkeypatch, system, refused):
    record = tmp_path / 'argv.json'
    binary = tmp_path / 'codex'
    binary.write_text(f'#!{sys.executable}\nimport sys,json,pathlib\na=sys.argv[1:]\n'
                      f'pathlib.Path({str(record)!r}).write_text(json.dumps(a))\n'
                      'pathlib.Path(a[a.index("--output-last-message")+1]).write_text("ok")\n')
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    cfg = json.loads((Path(__file__).parent / 'fixtures/ritma/0990609-codex.json').read_text())
    h = RitmaCodex({**cfg, 'system_prompt': system})
    mcp = tmp_path / 'mcp.json'
    mcp.write_text('{"mcpServers": {}}')
    if refused:
        with pytest.raises(HarnessError, match=r'harness ritma system_prompt: (NUL|oversize)'):
            h.run('user input', tmp_path, {}, mcp)
        assert not record.exists()
    else:
        assert h.run('user input', tmp_path, {}, mcp) == 'ok'
        argv = json.loads(record.read_text())
        assert 'developer_instructions=' + json.dumps(system) in argv
        assert not (tmp_path / 'AGENTS.override.md').exists()
