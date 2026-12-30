"""Claude private transport and Codex project-file refusals."""
import json
import os
import sys
from pathlib import Path

import pytest

from apu.harness import HarnessError, RitmaHarness
from apu.ritma_targets import RitmaCodex
from ritma_fixture import CONFIG

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX executable stubs')


@pytest.mark.parametrize('target', ['claude'])
@pytest.mark.parametrize('system_prompt', ['private-system-marker', '--private-system\n雪\x00end', 'S' * 140_000],
                         ids=['short', 'exact-utf8', '140000-chars'])
@pytest.mark.parametrize('exit_code', [0, 7], ids=['success', 'failure'])
def test_system_prompt_private_file_lifetime(tmp_path, monkeypatch, target, system_prompt, exit_code):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    record = tmp_path / 'received.json'
    binary = tmp_path / target
    binary.write_text(
        f'#!{sys.executable}\n'
        'import json, os, pathlib, stat, sys\n'
        'argv = sys.argv[1:]\n'
        'path = None\n'
        'if "--system-prompt-file" in argv:\n'
        '    path = pathlib.Path(argv[argv.index("--system-prompt-file") + 1])\n'
        '    content = path.read_bytes().decode("utf-8")\n'
        'elif pathlib.Path("AGENTS.override.md").exists():\n'
        '    path = pathlib.Path.cwd() / "AGENTS.override.md"\n'
        '    content = path.read_bytes().decode("utf-8")\n'
        'else:\n'
        '    content = None\n'
        'proc = pathlib.Path("/proc/self/cmdline")\n'
        f'pathlib.Path({str(record)!r}).write_text(json.dumps({{"argv": argv, "stdin": sys.stdin.read(), '
        '"content": content, "file": str(path) if path else None, '
        '"mode": stat.S_IMODE(path.stat().st_mode) if path else None, '
        '"cmdline": proc.read_bytes().decode("utf-8") if proc.exists() else None}))\n'
        'if "--output-last-message" in argv:\n'
        '    pathlib.Path(argv[argv.index("--output-last-message") + 1]).write_text("received")\n'
        'else:\n'
        '    print(json.dumps({"result": "received"}))\n'
        f'sys.exit({exit_code})\n'
    )
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    mcp = tmp_path / 'mcp.json'
    mcp.write_text('{"mcpServers": {}}')
    if target == 'claude':
        harness = RitmaHarness()
        harness.config = {**CONFIG, 'system_prompt': system_prompt}
    else:
        cfg = json.loads((Path(__file__).parent / 'fixtures/ritma/0990609-codex.json').read_text())
        harness = RitmaCodex({**cfg, 'system_prompt': system_prompt})
    harness.max_seconds = 5
    if exit_code:
        with pytest.raises(HarnessError):
            harness.run('ordinary input', tmp_path, {}, mcp)
    else:
        assert harness.run('ordinary input', tmp_path, {}, mcp) == 'received'
    seen = json.loads(record.read_text())
    assert seen['stdin'] == 'ordinary input'
    assert system_prompt not in '\0'.join(seen['argv'])
    if seen['cmdline'] is not None:
        assert system_prompt not in seen['cmdline']
    if target == 'codex':
        assert 'project_root_markers=["AGENTS.override.md"]' in seen['argv']
        limits = [arg for arg in seen['argv'] if arg.startswith('project_doc_max_bytes=')]
        assert len(limits) == 1
        assert int(limits[0].split('=', 1)[1]) >= len(system_prompt.encode('utf-8'))
        assert not any(arg.startswith('developer_instructions=') for arg in seen['argv'])
    assert seen['content'] == system_prompt
    assert seen['mode'] == 0o600
    assert not Path(seen['file']).exists()
    assert list(home.iterdir()) == []


@pytest.mark.parametrize('target', ['claude'])
@pytest.mark.parametrize('error', [OSError('spawn failed'), KeyboardInterrupt(), HarnessError('timed out')],
                         ids=['spawn-error', 'interrupt', 'timeout'])
def test_cleanup_on_supervisor_exception(tmp_path, monkeypatch, target, error):
    monkeypatch.setattr('shutil.which', lambda _: '/fake/cli')
    if target == 'claude':
        harness = RitmaHarness()
        harness.config = CONFIG.copy()
    else:
        cfg = json.loads((Path(__file__).parent / 'fixtures/ritma/0990609-codex.json').read_text())
        harness = RitmaCodex(cfg)
    mcp = tmp_path / 'mcp.json'
    mcp.write_text('{"mcpServers": {}}')
    paths = []

    def fail(cmd, *args, **kwargs):
        path = (Path(cmd[cmd.index('--system-prompt-file') + 1]) if target == 'claude'
                else tmp_path / 'AGENTS.override.md')
        assert path.exists()
        paths.append(path)
        raise error

    monkeypatch.setattr(harness, 'supervise', fail)
    with pytest.raises(type(error)):
        harness.run('input', tmp_path, {}, mcp)
    assert len(paths) == 1
    assert not paths[0].exists()


@pytest.mark.parametrize('name', ['AGENTS.md', 'AGENTS.override.md'])
@pytest.mark.parametrize('symlink', [False, True])
def test_codex_refuses_existing_instructions_without_replacing_them(tmp_path, monkeypatch, name, symlink):
    cfg = json.loads((Path(__file__).parent / 'fixtures/ritma/0990609-codex.json').read_text())
    path = tmp_path / name
    original = tmp_path / 'original'
    original.write_text('keep me')
    if symlink:
        path.symlink_to(original)
    else:
        path.write_text('keep me')
    harness = RitmaCodex(cfg)
    monkeypatch.setattr(harness, 'supervise', lambda *a, **kw: pytest.fail('must refuse before spawn'))
    with pytest.raises(HarnessError, match='system_prompt: .*already exists'):
        harness.run('input', tmp_path, {}, tmp_path / 'mcp.json')
    assert path.read_text() == 'keep me'
    assert path.is_symlink() == symlink
    assert original.read_text() == 'keep me'


def test_codex_context_and_instruction_budget_survive_repeated_runs(tmp_path, monkeypatch):
    monkeypatch.setattr('shutil.which', lambda _: '/fake/codex')
    cfg = json.loads((Path(__file__).parent / 'fixtures/ritma/0990609-codex.json').read_text())
    harness = RitmaCodex({**cfg, 'system_prompt': '雪' * 100})
    spec = {'name': 'example', 'context': ['notes.md']}
    mcp = tmp_path / 'mcp.json'
    mcp.write_text('{"mcpServers": {}}')

    def receive(cmd, *args, **kwargs):
        text = json.loads(next(arg.split('=', 1)[1] for arg in cmd if arg.startswith('developer_instructions=')))
        assert text.startswith('雪' * 100)
        assert '`notes.md` (in this work dir)' in text
        Path(cmd[cmd.index('--output-last-message') + 1]).write_text('received')
        return '', '', 0

    monkeypatch.setattr(harness, 'supervise', receive)
    for _ in range(2):
        assert harness.run('input', tmp_path, spec, mcp) == 'received'
        assert not (tmp_path / 'AGENTS.override.md').exists()
        assert not (tmp_path / 'AGENTS.md').exists()
