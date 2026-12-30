"""Failed product starts redact env locals; real children retain their values."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Same forced-exec driver as PR #139's test_repo_helpers_hide_env.py.
FORCE_PLUGIN = '\nimport linecache, os, subprocess, sys\n\nROOT = os.path.realpath(os.environ["FORCE_ROOT"]) + os.sep\nPATH, TEXT = os.environ["FORCE_SITE"].split("|", 1)\nMARK = os.environ["FORCE_MARK"]\nMISSING = "/nonexistent/apu-repo-helper-forced-start"\n_EXECUTE_CHILD = subprocess.Popen._execute_child\n_done = []\n\n\ndef _at_site():\n    frame = sys._getframe(2)\n    while frame is not None:\n        path = os.path.realpath(frame.f_code.co_filename)\n        if path == ROOT + PATH and TEXT in linecache.getline(path, frame.f_lineno):\n            return True\n        frame = frame.f_back\n    return False\n\n\ndef _execute_child(self, args, executable, *rest):\n    env = rest[4]\n    if env is not None and not _done and _at_site():\n        _done.append(1)\n        open(MARK, "w").close()\n        args, executable = [MISSING], MISSING\n    return _EXECUTE_CHILD(self, args, executable, *rest)\n\n\nsubprocess.Popen._execute_child = _execute_child\n'


def probe(tmp_path, kind, *, nul=False, invalid_env=False, malformed=None, details=False):
    (tmp_path / 'force_site_plugin.py').write_text(FORCE_PLUGIN)
    site = {'git': 'apu/cache.py|return subprocess.run',
            'harness': 'apu/harness.py|proc = subprocess.Popen',
            'ritma': 'apu/harness.py|proc = subprocess.run',
            'control': 'test_probe.py|subprocess.run'}[kind]
    body = {
        'git': 'from apu.cache import _git; _git(["--version"])',
        'harness': 'from apu.harness import ClaudeCodeHarness, foreign_cli_env; ClaudeCodeHarness().supervise(["true"], tmp_path, foreign_cli_env(), None)',
        'ritma': 'from apu.harness import RitmaHarness; RitmaHarness().prepare({"harness": {"manifest": "fake.yaml"}}, tmp_path)',
        'control': 'import os, subprocess; env = dict(os.environ); subprocess.run(["true"], env=env)',
    }[kind]
    if nul:
        body = {
            'git': 'from apu.run import check_repos; check_repos({"repos": [{"url": "https://x/a\\0b"}]})',
            'harness': 'from apu.harness import ClaudeCodeHarness, foreign_cli_env; ClaudeCodeHarness().supervise(["tr\\0ue"], tmp_path, foreign_cli_env(), None)',
        }[kind]
    if invalid_env:
        body = ('from apu.harness import ClaudeCodeHarness, foreign_cli_env; '
                'env = foreign_cli_env(); env["INVALID\\0KEY"] = "fake"; '
                'ClaudeCodeHarness().supervise(["true"], tmp_path, env, None)')
    if malformed == 'argv':
        body = 'from apu.harness import ClaudeCodeHarness, foreign_cli_env; ClaudeCodeHarness().supervise(["true", 5], tmp_path, foreign_cli_env(), None)'
    elif malformed in ('env_key', 'env_value'):
        assignment = 'env[5] = "fake"' if malformed == 'env_key' else 'env["INVALID"] = 5'
        body = ('from apu.harness import ClaudeCodeHarness, foreign_cli_env; '
                'env = foreign_cli_env(); ' + assignment + '; '
                'ClaudeCodeHarness().supervise(["true"], tmp_path, env, None)')
    elif malformed in ('ritma', 'ritma_valid'):
        from ritma_fixture import CONFIG
        config = dict(CONFIG, model=5 if malformed == 'ritma' else 'fake-model')
        builder = tmp_path / 'ritma'
        builder.write_text(f'#!{sys.executable}\nprint({json.dumps(config)!r})\n')
        builder.chmod(0o755)
        runner = tmp_path / 'claude'
        runner.write_text(f'#!{sys.executable}\nprint({json.dumps({"result": "fake answer"})!r})\n')
        runner.chmod(0o755)
        body = ('from apu.harness import RitmaHarness; h = RitmaHarness(); '
                'h.prepare({"harness": {"manifest": "fake.yaml"}}, tmp_path); '
                'assert h.run("hello", tmp_path, {}, tmp_path / "mcp.json") == "fake answer"')
    if malformed in ('path_key', 'path_value'):
        slot = 'env[BadPath()] = "fake"' if malformed == 'path_key' else 'env["zzzz_BAD"] = BadPath()'
        body = ('import os\n    from apu.harness import ChildEnv, ChildStart\n'
                '    import subprocess\n    class BadPath(os.PathLike):\n'
                '        def __fspath__(self):\n            raise RuntimeError("fspath refused")\n'
                '    env = ChildEnv(os.environ)\n    ' + slot + '\n'
                '    with ChildStart(["true"], env):\n        subprocess.Popen(["true"], env=env)')
    elif malformed == 'interrupt':
        body = ('import os, subprocess\n    from apu.harness import ChildEnv, ChildStart\n'
                '    original = os.fsencode\n'
                '    def interrupt(value):\n'
                '        if value == "zzzz_INTERRUPT":\n            raise KeyboardInterrupt("synthetic interrupt")\n'
                '        return original(value)\n'
                '    os.fsencode = interrupt\n    env = ChildEnv(os.environ)\n'
                '    env["zzzz_INTERRUPT"] = "fake"\n'
                '    try:\n        with ChildStart(["true"], env):\n            subprocess.Popen(["true"], env=env)\n'
                '    except KeyboardInterrupt:\n        raise RuntimeError("interrupted start")')
    if malformed in ('encoding_key', 'encoding_value'):
        slot = ('env[os.environ["AAA_FAKE_CANARY_TOKEN"] + "\\ud800"] = "fake"'
                if malformed == 'encoding_key' else
                'env["BAD"] = os.environ["AAA_FAKE_CANARY_TOKEN"] + "\\ud800"')
        body = ('import os\n    from apu.harness import ClaudeCodeHarness, foreign_cli_env\n'
                '    env = foreign_cli_env()\n    ' + slot + '\n'
                '    ClaudeCodeHarness().supervise(["true"], tmp_path, env, None)')
    elif malformed and malformed.startswith('model_locals_'):
        target = malformed.removeprefix('model_locals_')
        builder = tmp_path / 'ritma'
        builder.write_text(f'#!{sys.executable}\nimport json, os\n'
                           f'print(json.dumps({{"ritma": 1, "target": {target!r}, '
                           '"model": [os.environ["AAA_FAKE_CANARY_TOKEN"]]}))\n')
        builder.chmod(0o755)
        body = ('from apu.harness import RitmaHarness; '
                f'RitmaHarness().prepare({{"harness": {{"manifest": "fake.yaml", "target": {target!r}}}}}, tmp_path)')
    node = tmp_path / 'test_probe.py'
    node.write_text('def test_start(tmp_path):\n    ' + body + '\n')
    # Only synthetic data enter the child diagnostic.
    env = {'PATH': os.defpath, 'HOME': str(tmp_path),
           'PYTHONPATH': os.pathsep.join([str(tmp_path), str(ROOT), os.environ.get('PYTHONPATH', '')]),
           'AAA_FAKE_CANARY_TOKEN': 'fake-first-product-start-marker',
           'zzz_FAKE_CANARY_TOKEN': 'fake-last-product-start-marker',
           'FORCE_ROOT': str(tmp_path if kind == 'control' else ROOT),
           'FORCE_SITE': site, 'FORCE_MARK': str(tmp_path / 'forced'),
           'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'APU_RITMA': sys.executable}
    if malformed in ('ritma', 'ritma_valid') or (malformed and malformed.startswith('model_locals_')):
        env['APU_RITMA'] = str(tmp_path / 'ritma')
        env['PATH'] = str(tmp_path) + os.pathsep + os.defpath
    # Nested pytest shares the ancestor's test slot.
    for key in ('PAM_TEST_SLOT', 'PAM_TEST_GATE'):
        if key in os.environ:
            env[key] = os.environ[key]
    proc = subprocess.run([sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider',
                           *([] if nul or invalid_env or malformed else ['-p', 'force_site_plugin']),
                           '-vv', '-l', '--tb=long', '--basetemp', str(tmp_path / 'nested'), str(node)],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    shown = any(env[k] in proc.stdout + proc.stderr for k in
                ('AAA_FAKE_CANARY_TOKEN', 'zzz_FAKE_CANARY_TOKEN'))
    if details:
        return proc.returncode, shown, proc.stdout + proc.stderr
    return (tmp_path / 'forced').exists(), proc.returncode == 1, shown


@pytest.mark.parametrize('kind', ['git', 'harness', 'ritma'])
def test_failed_product_start_hides_env(tmp_path, kind):
    forced, failed, shown = probe(tmp_path, kind)
    assert forced and failed, 'forced start was not exercised'
    assert not shown, 'failed product start rendered environment values'


def test_plain_dict_known_negative(tmp_path):
    assert probe(tmp_path, 'control') == (True, True, True)


def test_supervised_child_receives_env(tmp_path):
    from apu.harness import ClaudeCodeHarness
    stdout, stderr, code = ClaudeCodeHarness().supervise(
        [sys.executable, '-c', 'import os; print(os.environ["FAKE_VAR"])'],
        tmp_path, {'FAKE_VAR': 'synthetic-child-value'}, None)
    diagnostic_ok = (stdout.strip(), stderr, code) == ('synthetic-child-value', '', 0)
    assert diagnostic_ok, 'supervised child environment changed'


def test_git_child_receives_env(tmp_path, monkeypatch):
    from apu.cache import _git
    binary = tmp_path / 'git'
    binary.write_text(f'#!{sys.executable}\nimport os; print(os.environ["FAKE_VAR"], os.environ["GIT_TERMINAL_PROMPT"])\n')
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('FAKE_VAR', 'synthetic-child-value')
    diagnostic_ok = _git([]).stdout.strip() == 'synthetic-child-value 0'
    assert diagnostic_ok, 'git child environment changed'


def test_child_env_display_and_values():
    from apu.harness import ChildEnv
    env = ChildEnv(FAKE_VAR='synthetic-child-value')
    assert 'synthetic-child-value' not in repr(env)
    assert 'synthetic-child-value' not in str(env)
    assert dict(env) == {'FAKE_VAR': 'synthetic-child-value'}


@pytest.mark.parametrize('kind', ['git', 'harness'])
def test_start_preserves_os_error_contract(tmp_path, monkeypatch, kind):
    import errno
    from apu.cache import _git
    from apu.harness import ClaudeCodeHarness
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(FileNotFoundError) as caught:
        if kind == 'git':
            _git([])
        else:
            ClaudeCodeHarness().supervise([str(tmp_path / 'absent')], tmp_path, {}, None)
    diagnostic_ok = caught.value.errno == errno.ENOENT
    assert diagnostic_ok, 'start error errno changed'
    diagnostic_ok = caught.value.filename == ('git' if kind == 'git' else str(tmp_path / 'absent'))
    assert diagnostic_ok, 'start error filename changed'


@pytest.mark.parametrize('kind', ['git', 'harness'])
def test_nul_product_argument_hides_env(tmp_path, kind):
    forced, failed, shown = probe(tmp_path, kind, nul=True)
    assert failed and not forced, 'NUL argument must fail without forced exec'
    assert not shown, 'NUL argument failure rendered environment values'


@pytest.mark.parametrize('operation', ['copy', 'or', 'ror'])
def test_child_env_copy_and_union_hide_values(operation):
    from apu.harness import ChildEnv
    env = ChildEnv(FAKE_VAR='synthetic-child-value')
    result = {'copy': lambda: env.copy(),
              'or': lambda: env | {'OTHER': 'right'},
              'ror': lambda: {'OTHER': 'left'} | env}[operation]()
    assert isinstance(result, ChildEnv)
    assert 'synthetic-child-value' not in repr(result)
    assert result['FAKE_VAR'] == env['FAKE_VAR']


def test_subprocess_value_error_hides_env(tmp_path):
    # Unlike an invalid argv, an invalid environment reaches subprocess and
    # exercises the ValueError traceback guard after env_list has been built.
    assert probe(tmp_path, 'harness', invalid_env=True) == (False, True, False)


@pytest.mark.parametrize('kind,index', [('git', 2), ('harness', 0)])
def test_nul_argument_refused_before_launch(tmp_path, monkeypatch, kind, index):
    from apu.cache import _git
    from apu.harness import ClaudeCodeHarness

    def forbidden(*args, **kwargs):
        pytest.fail('NUL argument reached subprocess')

    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    with pytest.raises(ValueError, match=rf'child args\[{index}\]: NUL'):
        if kind == 'git':
            _git(['ls-remote', 'https://x/a\0b'])
        else:
            ClaudeCodeHarness().supervise(['tr\0ue'], tmp_path, {}, None)


@pytest.mark.parametrize('malformed', ['argv', 'env_value', 'env_key', 'ritma'])
def test_type_error_product_start_hides_env(tmp_path, malformed):
    forced, failed, shown = probe(tmp_path, 'harness', malformed=malformed)
    assert not forced and failed, 'malformed start did not fail'
    assert not shown, 'TypeError failure rendered environment values'


def test_ritma_string_model_control(tmp_path):
    assert probe(tmp_path, 'harness', malformed='ritma_valid') == (False, False, False)


def test_nul_repo_url_names_field():
    from apu.run import RunError, check_repos
    with pytest.raises(RunError, match=r'repos\[0\].url:.*NUL'):
        check_repos({'repos': [{'url': 'https://x/a\0b'}]})


@pytest.mark.parametrize('malformed', ['path_key', 'path_value', 'interrupt'])
def test_start_guard_unusual_exceptions_hide_env(tmp_path, malformed):
    code, shown, output = probe(tmp_path, 'harness', malformed=malformed, details=True)
    assert code == 1, 'probe did not render a failing test'
    assert not shown, 'unusual start exception rendered environment values'
    if malformed == 'interrupt':
        interrupted = bool(re.search(r'^E\s+RuntimeError: interrupted start$', output, re.MULTILINE))
        assert interrupted, (
            'probe failed without reaching the fsencode interruption hook')


def test_ritma_model_type_refused_at_prepare(tmp_path, monkeypatch):
    from apu.harness import HarnessError, RitmaHarness
    from ritma_fixture import CONFIG
    monkeypatch.setattr('shutil.which', lambda _: '/fake/ritma')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw:
                        subprocess.CompletedProcess(a, 0, json.dumps(dict(CONFIG, model=5)), ''))
    with pytest.raises(HarnessError, match=r'ritma claude-code config model'):
        RitmaHarness().prepare({'harness': {'manifest': 'fake.yaml'}}, tmp_path)


@pytest.mark.parametrize('slot', ['key', 'value'])
def test_pathlike_env_refused_before_start(slot):
    from apu.harness import ChildStart
    env = {Path('NAME'): 'fake'} if slot == 'key' else {'NAME': Path('fake')}
    with pytest.raises(TypeError, match='child environment:'):
        with ChildStart(['true'], env):
            pytest.fail('PathLike environment reached the start body')


@pytest.mark.parametrize('model', [
    {'credential': 'synthetic-rejected-model-canary-142'},
    ['synthetic-rejected-model-canary-142'],
])
def test_ritma_model_refusal_diagnostic_never_echoes_value(tmp_path, monkeypatch, model):
    from apu.harness import HarnessError, RitmaHarness
    from ritma_fixture import CONFIG
    monkeypatch.setattr('shutil.which', lambda _: '/fake/ritma')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw:
                        subprocess.CompletedProcess(a, 0, json.dumps(dict(CONFIG, model=model)), ''))
    with pytest.raises(HarnessError) as caught:
        RitmaHarness().prepare({'harness': {'manifest': 'fake.yaml'}}, tmp_path)
    diagnostic = str(caught.value)
    assert 'ritma claude-code config model' in diagnostic
    assert 'synthetic-rejected-model-canary-142' not in diagnostic


@pytest.mark.parametrize('malformed', ['encoding_key', 'encoding_value',
    'model_locals_claude-code', 'model_locals_codex', 'model_locals_cursor'])
def test_rejected_values_absent_from_traceback_locals(tmp_path, malformed):
    code, shown, output = probe(tmp_path, 'harness', malformed=malformed, details=True)
    assert code == 1, 'rejection probe did not fail'
    refused = ('child environment:' in output if malformed.startswith('encoding_')
               else 'config model:' in output)
    assert not shown, 'rejected value leaked through traceback locals'
    assert refused, 'expected field-only refusal was not reached'


@pytest.mark.parametrize('slot', ['key', 'value'])
def test_unencodable_environment_refused_before_launch(tmp_path, monkeypatch, slot):
    from apu.harness import ClaudeCodeHarness, ChildEnv
    env = ChildEnv({'BAD': 'synthetic\ud800'} if slot == 'value'
                   else {'synthetic\ud800': 'fake'})

    def forbidden(*args, **kwargs):
        pytest.fail('unencodable environment reached subprocess')

    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    with pytest.raises(ValueError, match='child environment:.*cannot be encoded'):
        ClaudeCodeHarness().supervise(['true'], tmp_path, env, None)


def test_environment_encoding_preserves_bytes_and_surrogateescape():
    from apu.harness import ChildEnv, ChildStart
    env = ChildEnv({b'BYTES': b'\xff', 'ESCAPED': os.fsdecode(b'\xff')})
    with ChildStart(['true'], env):
        assert env[b'BYTES'] == b'\xff'
        assert os.fsencode(env['ESCAPED']) == b'\xff'
