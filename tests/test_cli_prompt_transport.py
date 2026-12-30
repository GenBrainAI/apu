"""Real subprocess transport, with no vendor calls or credentials."""
import json
import os
import sys
from pathlib import Path

import pytest

from apu.codex import CodexHarness
from apu.cursor import CursorHarness
from apu.ritma_targets import RitmaCodex, RitmaCursor

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX executable stubs')
FIXTURES = Path(__file__).parent / 'fixtures' / 'ritma'


def runner(kind):
    if kind == 'codex':
        return CodexHarness()
    if kind == 'cursor':
        return CursorHarness()
    target = kind.removeprefix('ritma-')
    config = json.loads((FIXTURES / f'0990609-{target}.json').read_text())
    return (RitmaCodex if target == 'codex' else RitmaCursor)(config)


@pytest.mark.parametrize('kind', ['codex', 'cursor', 'ritma-codex', 'ritma-cursor'])
@pytest.mark.parametrize('prompt', ['private-prompt-marker', '--private-prompt\n雪\x00end', 'P' * 140_000],
                         ids=['short', 'exact-utf8', '140000-chars'])
def test_prompt_reaches_stdin_and_never_argv(tmp_path, monkeypatch, kind, prompt):
    binary = tmp_path / ('codex' if kind.endswith('codex') else 'cursor-agent')
    record = tmp_path / 'received.json'
    binary.write_text(
        f'#!{sys.executable}\n'
        'import json, pathlib, sys\n'
        'argv = sys.argv[1:]\n'
        # Codex only uses stdin as the whole prompt with the explicit sentinel.
        'if pathlib.Path(sys.argv[0]).name == "codex":\n'
        '    assert argv[-2:] == ["--", "-"]\n'
        'data = sys.stdin.buffer.read()\n'
        'proc = pathlib.Path("/proc/self/cmdline")\n'
        f'pathlib.Path({str(record)!r}).write_text(json.dumps({{"argv": argv, "stdin": data.decode("utf-8"), '
        '"cmdline": proc.read_bytes().decode("utf-8") if proc.exists() else None}))\n'
        'if "--output-last-message" in argv:\n'
        '    pathlib.Path(argv[argv.index("--output-last-message") + 1]).write_text("received")\n'
        'else:\n'
        '    print(json.dumps({"type": "result", "result": "received"}))\n'
    )
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    mcp = tmp_path / 'mcp.json'
    mcp.write_text('{"mcpServers": {}}')
    harness = runner(kind)
    harness.max_seconds = 5
    assert harness.run(prompt, tmp_path, {}, mcp) == 'received'
    seen = json.loads(record.read_text())
    assert seen['stdin'] == prompt
    assert prompt not in '\0'.join(seen['argv'])
    if seen['cmdline'] is not None:
        assert prompt not in seen['cmdline']
