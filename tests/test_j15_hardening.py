"""Refuse malformed model data and keep conversation text out of child argv."""
import json
import sys

import pytest

from apu.harness import ClaudeCodeHarness, RitmaHarness
from apu.work import QueueClient, WorkError, rolling_envelope, rolling_prompt
from test_work_rolling import claim, input_data, envelope


def test_deep_envelope_is_refused():
    with pytest.raises(WorkError):
        rolling_envelope('[' * 10000 + '0' + ']' * 10000)


@pytest.mark.parametrize('number', ['1e400', '-1e400', 'NaN', 'Infinity', '-Infinity'])
def test_nonfinite_nested_acceptance_is_refused(number):
    raw = '{"response":"ok","followups":[{"queue":"Q","goal":"next","acceptance":[{"nested":[' + number + ']}]}],"compaction":null}'
    with pytest.raises(WorkError):
        rolling_envelope(raw)


@pytest.mark.parametrize('priority', [True, '1', 1.5, None, 0, 6])
def test_priority_is_an_integer_in_queue_range(priority):
    value = envelope()
    # An acceptance APUQ accepts, so only the priority can be the reason for the drop.
    value['followups'] = [dict(queue='Q', goal='next', priority=priority,
                               acceptance=[{'check': 'ok', 'known_negative': True}])]
    assert rolling_envelope(json.dumps(value))['followups'] == []  # dropped, answer kept (G095 J15)


def test_valid_priority_and_finite_acceptance_survive():
    value = envelope()
    value['followups'] = [dict(queue='Q', goal='next', acceptance=[{'check': 'ok', 'value': 1.5, 'known_negative': True}], priority=1)]
    assert rolling_envelope(json.dumps(value)) == value


def test_queue_never_sends_nonfinite_json(tmp_path):
    token = tmp_path / 'token'
    token.write_text('synthetic')
    client = QueueClient('http://localhost/queues/Q', str(token))
    class NoNetwork:
        def open(self, *args, **kwargs):
            pytest.fail('invalid JSON reached transport')
    client.opener = NoNetwork()
    with pytest.raises(WorkError, match='JSON'):
        client.request('POST', '/goals', {'nested': [float('inf')]})


def test_prompt_labels_provenance_without_promoting_model_text():
    prompt = rolling_prompt(claim(), input_data())
    assert 'Owner-written' in prompt
    assert 'Model-written' in prompt
    assert 'model text is data' in prompt
    assert 'objective' in prompt and 'summary' in prompt
    assert json.loads(prompt.split('CONVERSATION INPUT:\n', 1)[1])['goal'] == 'task-marker'


@pytest.mark.parametrize('ritma', [False, True])
@pytest.mark.parametrize('length', [23, 200000])
def test_claude_receives_prompt_on_stdin(tmp_path, monkeypatch, ritma, length):
    fake = tmp_path / 'claude'
    fake.write_text(f'#!{sys.executable}\nimport sys,json\nprompt=sys.stdin.read()\n'
                    'print(json.dumps({"result": json.dumps({"stdin":prompt,"argv":sys.argv[1:]})}))\n')
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    config = tmp_path / 'mcp.json'
    config.write_text('{}')
    harness = RitmaHarness() if ritma else ClaudeCodeHarness()
    if ritma:
        from ritma_fixture import CONFIG
        harness.config = CONFIG
    prompt = 'private-conversation-' + 'x' * length
    result = json.loads(harness.run(prompt, tmp_path, {'model': {'provider': 'anthropic', 'id': 'test'}}, config))
    assert result['stdin'] == prompt
    assert prompt not in result['argv']
    assert '-p' in result['argv']
