"""Zero-network/zero-model controls for test-only real-model acceptance instrumentation."""
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

FIXTURE = Path(__file__).parent / 'integration' / 'g032_real_model.py'
# The integration runner imports the local shared integration helper.
sys.path.insert(0, str(FIXTURE.parent))
HELPERS = runpy.run_path(str(FIXTURE))
sys.path.pop(0)
GOOD = {'response': 'KEEP BLUE', 'followups': [], 'compaction': None}
CASES = [({}, 'missing_result', 'missing'),
         ({'result': None}, 'nonstring_result', 'null'),
         ({'result': 1}, 'nonstring_result', 'number'),
         ({'result': {}}, 'nonstring_result', 'object'),
         ({'result': 'plain text'}, 'invalid_inner_json', 'string'),
         ({'result': '```json\n{}\n```'}, 'invalid_inner_json', 'string'),
         ({'result': '[]'}, 'wrong_type', 'string'),
         ({'result': '{}'}, 'wrong_fields', 'string'),
         ({'result': json.dumps({**GOOD, 'private_arbitrary_field': 'do not report'})}, 'wrong_fields', 'string'),
         ({'result': '{"response":"a","response":"b","followups":[],"compaction":null}'}, 'strict_validation', 'string'),
         ({'result': '{"response":"a","followups":[],"compaction":NaN}'}, 'strict_validation', 'string'),
         ({'result': json.dumps({**GOOD, 'followups': {}})}, 'strict_validation', 'string'),
         ({'result': json.dumps({**GOOD, 'compaction': {'requested_by_model': False, 'summary': 'a'}})}, 'strict_validation', 'string')]


@pytest.mark.parametrize('wire,classification,kind', CASES)
def test_content_free_envelope_diagnostic(wire, classification, kind):
    answer, diagnostic = HELPERS['envelope_diagnostic'](wire)
    diagnostic_ok = bool(answer is None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:37'
    assert diagnostic['classification'] == classification
    assert diagnostic['result_type'] == kind
    serialized = json.dumps(diagnostic)
    diagnostic_ok = bool('private_arbitrary_field' not in serialized and 'do not report' not in serialized)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:41'
    assert all(type(v) is bool for v in diagnostic['required_fields'].values())
    if classification == 'invalid_inner_json':
        assert type(diagnostic['json_error_line']) is int
        assert type(diagnostic['json_error_column']) is int
    assert diagnostic['fence_present'] is (isinstance(wire.get('result'), str) and wire['result'].startswith('```'))


def test_valid_envelope_uses_production_validator(monkeypatch):
    import apu.work
    calls = []
    original = apu.work.rolling_envelope
    def checked(text):
        calls.append(text)
        return original(text)
    monkeypatch.setattr(apu.work, 'rolling_envelope', checked)
    answer, metadata = HELPERS['envelope_diagnostic']({'result': json.dumps(GOOD)})
    diagnostic_ok = bool(answer == GOOD and metadata['classification'] == 'valid')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:58'
    diagnostic_ok = bool(calls == [json.dumps(GOOD)])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:59'


@pytest.mark.parametrize('content', ['sk-ant-SYNTHETIC_ONLY', '-----BEGIN PRIVATE KEY-----',
    'Authorization: synthetic', 'Bearer synthetic_test_marker', 'fixture-token',
    '{"result":"sk\\u002dant\\u002dSYNTHETIC_ONLY"}'])
def test_scanner_refuses_synthetic_controls(content):
    with pytest.raises(RuntimeError, match='scanner refused'):
        HELPERS['scan_stdout'](content, ['fixture-token'])


@pytest.mark.parametrize('wire,classification,kind', CASES)
def test_adapter_rejects_before_answer_artifact_without_real_process(tmp_path, wire, classification, kind, approval_absent=False):
    (tmp_path / 'calls').mkdir()
    (tmp_path / 'tokens').write_text('[]')
    class FakeProcess:
        pid = 99999999
        returncode = 0
        def communicate(self, *args, **kwargs):
            return json.dumps(wire), None
        def poll(self):
            return 0
    fake_subprocess = SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(stdout='2.1.296 (Claude Code)', returncode=0),
        Popen=lambda *a, **kw: FakeProcess(), PIPE=-1, DEVNULL=-3, TimeoutExpired=subprocess.TimeoutExpired)
    helpers = {**HELPERS, 'require_committed': lambda *a: None}
    namespace = {'settings': {'runner': str(FIXTURE), 'head': 'fake', 'synthetic_scan': str(tmp_path/'tokens'),
        'trace': str(tmp_path), 'calls': str(tmp_path/'calls'), 'call_cap': 3, 'interim': True,
        'seat_home': str(tmp_path), 'use_login_directory': False, 'model': 'fake'},
        'Path': Path, 'hashlib': hashlib, 'json': json, 'sys': SimpleNamespace(path=[], argv=['adapter', '-p'],
            stdin=io.StringIO('CONVERSATION INPUT:\n' + json.dumps({'goal': 'stage-A', 'instructions': 'instructions-A'}))),
        'runpy': SimpleNamespace(run_path=lambda *a: helpers), 'time': time,
        'signal': SimpleNamespace(SIGKILL=9, SIGTERM=15, SIGINT=2, signal=lambda *a: None),
        'os': SimpleNamespace(killpg=lambda *a: pytest.fail('unexpected process kill')),
        'subprocess': fake_subprocess}
    if approval_absent:
        namespace['settings'].update(structured_output_test=True,
                                     cso_approval_file=str(tmp_path/'missing-approval.json'))
        def no_process(*args, **kwargs):
            pytest.fail('approval refusal must precede every provider process')
        fake_subprocess.run = no_process
        fake_subprocess.Popen = no_process
    adapter = HELPERS['ADAPTER'].replace('import runpy, time, signal\n', '', 1)
    if classification == 'valid':
        exec(compile(adapter, 'fake-only-adapter', 'exec'), namespace)
        diagnostic_ok = bool(json.loads((tmp_path/'A-answer.json').read_text()) == GOOD)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:103'
        diagnostic_ok = bool((tmp_path/'A-output.txt').read_text() == wire['result'])
        assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:104'
        return
    with pytest.raises(SystemExit):
        exec(compile(adapter, 'fake-only-adapter', 'exec'), namespace)
    failure = json.loads((tmp_path/'A-failure.json').read_text())
    if approval_absent:
        assert failure['category'] == 'fixture_guard'
        assert not (tmp_path/'A-version.json').exists()
        assert not list((tmp_path/'calls').iterdir())
        assert not (tmp_path/'A-answer.json').exists()
        return
    if classification == 'scanner_refusal':
        assert failure['category'] == classification
    else:
        assert failure['envelope_diagnostic']['classification'] == classification
    assert not (tmp_path/'A-answer.json').exists()
    assert not (tmp_path/'A-output.txt').exists()
    assert (tmp_path/'A-version.json').exists()
    assert len(list((tmp_path/'calls').glob('call-*'))) == 1


def test_compaction_metrics_use_declared_wire_size_and_unicode_bytes():
    def wire(summary, messages, revision):
        payload = {'goal': 'stage', 'objective': 'keep café', 'summary': summary,
                   'messages': messages, 'revision': revision}
        count = len(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return {**payload, 'input_chars': count, 'context_budget_chars': 20000, 'compaction_recommended': False}
    before = wire(None, [{'role':'user', 'content':'café ' * 100}], 1)
    after = wire('café retained', [], 2)
    metrics = HELPERS['compaction_metrics'](before, after,
        {'response':'café', 'summary':'café retained', 'messages':[]}, 'café')
    assert metrics['active_history_before']['utf8_bytes'] > metrics['active_history_before']['chars']
    assert metrics['active_history_after']['chars'] < metrics['active_history_before']['chars']
    assert metrics['model_output'] == {'chars':4, 'utf8_bytes':5}
    assert metrics['token_counts'] is None
    with pytest.raises(AssertionError):
        HELPERS['compaction_metrics']({**before, 'input_chars': 0}, after,
            {'response':'café', 'summary':'café retained', 'messages':[]}, 'café')


def test_adapter_success_control_writes_validated_artifacts(tmp_path):
    test_adapter_rejects_before_answer_artifact_without_real_process(
        tmp_path, {'result': json.dumps(GOOD)}, 'valid', 'string')


def test_adapter_scanner_refuses_before_artifacts(tmp_path):
    test_adapter_rejects_before_answer_artifact_without_real_process(
        tmp_path, {'result': json.dumps({**GOOD, 'response': 'sk-ant-SYNTHETIC_ONLY'})},
        'scanner_refusal', 'string')
    diagnostic_ok = bool('SYNTHETIC_ONLY' not in ''.join(p.read_text() for p in tmp_path.glob('*.json')))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:153'


def test_structured_candidate_exact_argv_and_legacy_unchanged(tmp_path):
    addition = HELPERS['STRUCTURED_ARGV_ADDITION']
    # Golden digest of the exact two proposed argv strings, including schema whitespace.
    assert hashlib.sha256(json.dumps(addition, separators=(',', ':')).encode()).hexdigest() == 'a60e670fa2c782891d0fe577bb9c3056f4cd82e93be0fdcfae93153f8def69c4'
    settings = {'model': 'fake', 'interim': True, 'head': 'a'*40}
    legacy = HELPERS['fixture_argv'](settings, [])
    assert legacy == ['/app/bin/claude', '-p', '--output-format', 'json', '--model', 'fake',
        '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
        '--setting-sources', '', '--settings', '{}', '--no-session-persistence', '--max-turns', '2']
    approval = tmp_path/'synthetic-approval.json'
    approval.write_text(json.dumps({'decision': 'CSO-APPROVE', 'scope': 'G032-fixture-json-schema',
        'fixture_head': settings['head'], 'argv_addition': addition}))
    settings.update(structured_output_test=True, cso_approval_file=str(approval))
    assert HELPERS['fixture_argv'](settings, []) == legacy + addition
    with pytest.raises(RuntimeError, match='interim fixture'):
        HELPERS['fixture_argv']({**settings, 'interim': False}, [])
    for record in ({}, {'decision': 'proposed'},
                   {**json.loads(approval.read_text()), 'fixture_head': 'b'*40}):
        approval.write_text(json.dumps(record))
        with pytest.raises(RuntimeError, match='CSO approval'):
            HELPERS['fixture_argv'](settings, [])


def test_structured_candidate_missing_approval_starts_no_process(tmp_path):
    test_adapter_rejects_before_answer_artifact_without_real_process(
        tmp_path, {}, 'missing_result', 'missing', approval_absent=True)


def test_structured_candidate_does_not_relax_fence_or_missing_result_parser():
    raw = json.dumps(GOOD)
    diagnostic_ok = bool(HELPERS['envelope_diagnostic']({'result': raw})[0] == GOOD)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:186'
    for wire in ({'result': '```json\n' + raw + '\n```'}, {'structured_output': GOOD}):
        diagnostic_ok = bool(HELPERS['envelope_diagnostic'](wire)[0] is None)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:188'


# Sanitized diagnostics (G032, after the 2b3bcd7 run failed at stage B with no named check).
import ast


def check_labels(source):
    return {node.args[0].value for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'check'
            and node.args and isinstance(node.args[0], ast.Constant)}


def bare_asserts(source):
    return [ast.get_source_segment(source, node.test) for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Assert)]


def test_every_check_label_is_known_and_every_known_label_is_used():
    assert check_labels(FIXTURE.read_text()) == HELPERS['CHECK_NAMES']


def test_no_bare_assert_remains_in_the_run():
    # The only assert left is argument validation before any run starts.
    source = FIXTURE.read_text()
    assert bare_asserts(source) == ['len(args.apuq_head) == 40 and all(c in "0123456789abcdef" for c in args.apuq_head)']
    # Known-negative: a reintroduced bare assert in the run would fail with no check label.
    mutated = source.replace('check("stage.worker_exit", status == 0, returncode=status)', 'assert status == 0', 1)
    assert mutated != source and len(bare_asserts(mutated)) == 2


def test_failed_check_records_only_its_label():
    secret = 'SYNTHETIC-MODEL-TEXT-7f3c'
    with pytest.raises(HELPERS['CheckFailed']) as caught:
        HELPERS['check']('stage.response_markers', secret in 'KEEP BLUE')
    diagnostic_ok = bool(str(caught.value) == 'stage.response_markers' and caught.value.args == ('stage.response_markers',))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:223'
    meta = HELPERS['failure_metadata']('fixture_assertion', 'B', check=caught.value.check)
    diagnostic_ok = bool(meta['check'] == 'stage.response_markers' and secret not in json.dumps(meta))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:225'
    assert set(meta) == {'category', 'stage', 'returncode', 'subtype', 'check', 'exception_type'}
    diagnostic_ok = bool(HELPERS['failure_metadata']('fixture_assertion', 'B', check='stage.' + secret)['check'] is None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:227'
    with pytest.raises(ValueError):
        HELPERS['check']('not-a-check', True)


def test_worker_exit_status_is_an_integer_only():
    error = HELPERS['CheckFailed']('stage.worker_exit', returncode=3)
    assert HELPERS['failure_metadata']('fixture_assertion', 'B', returncode=error.returncode, check=error.check)['returncode'] == 3
    assert HELPERS['CheckFailed']('stage.worker_exit', returncode='3: output').returncode is None


def test_exception_type_is_allowlisted_name_only():
    meta = HELPERS['failure_metadata']
    assert meta('runner_exception', 'B', exception_type='KeyError')['exception_type'] == 'KeyError'
    diagnostic_ok = bool(meta('runner_exception', 'B', exception_type='SYNTHETIC-SECRET-Error')['exception_type'] is None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:241'
    diagnostic_ok = bool(meta('runner_exception', 'B', exception_type='KeyError: secret')['exception_type'] is None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_real_model_fixture.py:242'
