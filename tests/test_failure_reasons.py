"""T5 classification and supervisor transport. Live CLI checks are run by the maintainer."""
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from apu.harness import ClaudeCodeHarness, EchoHarness, HarnessError


def failure_api():
    from apu.failure import HarnessLimit, reason_of, retry_after
    return HarnessLimit, reason_of, retry_after


def test_echo_limit_classified(monkeypatch, tmp_path):
    limit, reason_of, retry_after = failure_api()
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    with pytest.raises(limit) as caught:
        EchoHarness().run('x', tmp_path, {}, tmp_path / 'mcp')
    diagnostic_ok = bool(reason_of(caught.value) == 'limit')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    from datetime import datetime, timezone
    reset = datetime.fromisoformat(retry_after(caught.value).replace('Z', '+00:00'))
    assert 3500 < (reset - datetime.now(timezone.utc)).total_seconds() < 3700


def test_echo_error_classified(monkeypatch, tmp_path):
    _, reason_of, retry_after = failure_api()
    monkeypatch.setenv('APU_ECHO_RESULT', 'error')
    with pytest.raises(HarnessError) as caught:
        EchoHarness().run('secret-goal', tmp_path, {}, tmp_path / 'mcp')
    diagnostic_ok = bool(reason_of(caught.value) == 'harness_error')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(retry_after(caught.value) is None)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool('secret-goal' not in str(caught.value))
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def claude(monkeypatch, tmp_path, output, code=0, stderr=''):
    harness = ClaudeCodeHarness()
    monkeypatch.setattr('apu.harness.shutil.which', lambda _: '/stub/claude')
    monkeypatch.setattr(harness, 'supervise', lambda *a, **kw: (output, stderr, code))
    return lambda: harness.run('goal-canary', tmp_path, {}, tmp_path / 'mcp')


def test_echo_switch_ignored_by_claude_harness(monkeypatch, tmp_path):
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    import sys
    stub = tmp_path / 'claude'
    stub.write_text('#!' + sys.executable + '\nimport sys\nsys.stdin.read()\n'
                    + 'print(\'{"result":"ok"}\')\n')
    stub.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path))
    harness = ClaudeCodeHarness()
    assert harness.run('echo-switch probe', tmp_path, {}, tmp_path / 'mcp') == 'ok'
    monkeypatch.delenv('APU_ECHO_RESULT')
    assert harness.run('echo-switch probe', tmp_path, {}, tmp_path / 'mcp') == 'ok'
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    limit, _, _ = failure_api()
    with pytest.raises(limit):
        EchoHarness().run('x', tmp_path, {}, tmp_path / 'mcp')


@pytest.mark.parametrize('payload', [
    {'is_error': True, 'subtype': 'error_during_execution', 'result': 'MODEL-CANARY'},
    {'is_error': True, 'subtype': 'MODEL-CANARY\nforged: line', 'result': 'MODEL-CANARY'},
    [], None, 'unexpected', 7,
])
def test_claude_other_error_harness_error(monkeypatch, tmp_path, payload):
    _, reason_of, retry_after = failure_api()
    with pytest.raises(HarnessError) as caught:
        claude(monkeypatch, tmp_path, json.dumps(payload), code=1)()
    diagnostic_ok = bool(reason_of(caught.value) == 'harness_error')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(retry_after(caught.value) is None)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool('MODEL-CANARY' not in str(caught.value))
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_claude_non_json_excerpt_bounded(monkeypatch, tmp_path):
    _, reason_of, _ = failure_api()
    with pytest.raises(HarnessError) as caught:
        claude(monkeypatch, tmp_path, '', code=9, stderr='LOCAL-CANARY ' + 'x ' * 700)()
    diagnostic_ok = bool(reason_of(caught.value) == 'harness_error')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool('exit 9, no JSON answer: LOCAL-CANARY' in str(caught.value))
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(len(str(caught.value)) < 560)
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_run_preserves_limit(monkeypatch, tmp_path):
    from apu import run
    limit, reason_of, retry_after = failure_api()
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    spec = {'name': 'fixture', 'repos': [], 'harness': {'name': 'echo'}}
    with pytest.raises(run.RunError) as caught:
        run.run(spec, 'x', workdir=tmp_path / 'work', cache_dir=tmp_path / 'cache')
    diagnostic_ok = bool(reason_of(caught.value) == 'limit')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(retry_after(caught.value))
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(isinstance(caught.value.__cause__, limit))
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_parent_reads_real_child_failure(monkeypatch, tmp_path):
    from apu import work
    failure_api()
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    spec = {'name': 'fixture', 'repos': [], 'harness': {'name': 'echo'}}
    goal = {'ref': 'q:1', 'worker': 'w', 'claim_generation': 1, 'lease_expires': time.time() + 30}
    with pytest.raises(work.ExecutionRefused) as caught:
        work.execute(spec, tmp_path, None, 'x', None, goal, 10, 10)
    diagnostic_ok = bool(caught.value.reason == 'harness echo: usage limit reached')
    assert diagnostic_ok, 'the one refusal record carries the safe reason'
    diagnostic_ok = bool(caught.value.reason_code == 'limit')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(caught.value.retry_after)
    assert diagnostic_ok, 'failure diagnostic contract must hold'


@pytest.mark.parametrize('exception,expected', [(KeyboardInterrupt(), 'stopped'),
    (TimeoutError('local timeout'), 'timeout'), (ValueError('local-canary'), 'harness_error')])
def test_reason_fixed_set(exception, expected):
    _, reason_of, retry_after = failure_api()
    assert reason_of(exception) == expected
    assert retry_after(exception) is None


def refusal(record):
    import io
    from apu.work import _refusal
    return _refusal(io.BytesIO(json.dumps(record).encode() + b'\n'))  # the child print()s one line


@pytest.mark.parametrize('payload', [
    {'error': 'harness echo: usage limit reached', 'reason_code': 'limit', 'retry_after': '2030-01-01T00:00:00Z'},
    {'error': 'harness echo: stopped after max_seconds 5', 'reason_code': 'timeout', 'retry_after': None},
])
def test_child_failure_decoder(payload):
    exc = refusal(payload)
    diagnostic_ok = bool(exc.reason == payload['error'])
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(exc.reason_code == payload['reason_code'])
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(exc.retry_after == payload['retry_after'])
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_child_refusal_without_a5_fields_is_166_default():
    exc = refusal({'error': 'repos[0].url: not reachable'})
    assert (exc.reason, exc.reason_code, exc.retry_after) == ('repos[0].url: not reachable', 'harness_error', None)


@pytest.mark.parametrize('payload', [{'error': 'x', 'reason_code': 'unknown', 'retry_after': None},
    {'error': 'x', 'reason_code': 3, 'retry_after': None},
    {'error': 'x', 'reason_code': 'limit', 'retry_after': 'MODEL-CANARY'},
    {'error': 'x', 'reason_code': 'limit', 'retry_after': '2030-01-01T00:00:00+00:00'},
    {'error': 'x', 'reason_code': 'harness_error', 'retry_after': '2030-01-01T00:00:00Z'},
    {'error': 'x', 'failure': {'reason_code': 'stopped', 'message': 'x', 'retry_after': None}},
    {'error': 'x', 'reason_code': 'stopped', 'retry_after': None, 'message': 'MODEL-CANARY'}])
def test_child_failure_decoder_rejects_malformed(payload):
    from apu.work import WorkError
    with pytest.raises(WorkError, match='invalid failure record'):
        refusal(payload)


from t5_live_cases import (test_echo_limit_worker_exit_6_reason_limit,
    test_echo_error_worker_exit_1_harness_error, test_worker_stop_releases_reason_stopped,
    test_foreground_ctrl_c_children_130_counted_as_0)

from t4_harness import live


def test_claude_structured_limit_classified(monkeypatch, tmp_path):
    """Synthetic protocol control; not the required captured 11-29 fixture."""
    limit, reason_of, retry_after = failure_api()
    payload = {'is_error': True, 'subtype':'usage_limit', 'resets_at':'2030-01-01T00:00:00Z',
               'result':'MODEL-CANARY'}
    with pytest.raises(limit) as caught:
        claude(monkeypatch, tmp_path, json.dumps(payload), code=1)()
    diagnostic_ok = bool(reason_of(caught.value) == 'limit')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(retry_after(caught.value) == '2030-01-01T00:00:00Z')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(str(caught.value) == 'harness claude-code: usage limit reached, resets 2030-01-01T00:00:00Z')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool('MODEL-CANARY' not in str(caught.value))
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_claude_limit_fixture_classified(monkeypatch, tmp_path):
    """G08/R1: real captured stdout only; never substitute a synthetic payload."""
    import sys
    fixture = Path(__file__).parent / 'fixtures' / 'claude_usage_limit.json'
    if not fixture.is_file():
        pytest.skip('G08/R1 NOT-MEASURED: real Claude usage-limit capture absent; '
                    'await maintainer Mac capture at tests/fixtures/claude_usage_limit.json')
    # Execute a real child through the harness supervisor. The capture stays in
    # the fixture, rather than appearing in stub source or assertion operands.
    stub = tmp_path / 'claude'
    stub.write_text('#!' + sys.executable + '\nimport pathlib, sys\n'
                    + 'sys.stdin.read()\n'
                    + 'sys.stdout.buffer.write(pathlib.Path(' + repr(str(fixture.resolve()))
                    + ').read_bytes())\nsys.exit(1)\n')
    stub.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path))
    limit, reason_of, retry_after = failure_api()
    with pytest.raises(limit) as caught:
        ClaudeCodeHarness().run('fixture probe', tmp_path, {}, tmp_path / 'mcp')
    diagnostic_ok = bool(reason_of(caught.value) == 'limit')
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    reset = retry_after(caught.value)
    assert reset is not None, 'captured limit must supply a usable reset timestamp'
    diagnostic_ok = bool(str(caught.value) == 'harness claude-code: usage limit reached, resets ' + reset)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
