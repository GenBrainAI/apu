"""Release reason fields must never carry goal or harness output."""
from types import SimpleNamespace
import time
import pytest

from apu import work


@pytest.mark.parametrize('reason', ['limit', 'harness_error', 'timeout', 'stopped'])
def test_release_fixed_note(monkeypatch, tmp_path, reason):
    from apu.failure import reason_of
    canary = 'release-canary-private-model-output'
    goal = {'ref': 'q:1', 'worker': 'w', 'goal': canary, 'claim_generation': 1,
            'lease_expires': time.time() + 60}
    transitions = []
    class Client:
        queue_path = '/queues/q'
        def request(self, *args): return {'goal': goal}
        def transition(self, ref, action, **fields):
            transitions.append((action, fields))
    reset = '2030-01-01T00:00:00Z' if reason == 'limit' else None
    kind = {'limit': 'harness echo: usage limit reached', 'harness_error': 'harness echo: run failed',
            'timeout': 'harness echo: stopped after max_seconds 10'}
    # The child sends safe_reason(str(RunError)) (#166): the harness output after its kind never crosses.
    raw = kind.get(reason, 'harness echo: run failed') + ': ' + canary
    assert canary in raw  # known-negative: the raw harness text carries the canary
    error = KeyboardInterrupt() if reason == 'stopped' else work.ExecutionRefused(work.safe_reason(raw), reason, reset)
    def fail(*args): raise error
    monkeypatch.setattr(work, 'execute', fail)
    args = SimpleNamespace(client=Client(), legacy_goals=True, max_tasks=1, poll_interval=.1,
        idle_timeout=1, harness=None, heartbeat_interval=10, task_timeout=10)
    with pytest.raises(type(error)):
        work.work({'harness': {'name': 'echo'}}, tmp_path, args)
    assert len(transitions) == 1
    action, fields = transitions[0]
    assert action == 'release'
    assert fields['reason_code'] == reason
    assert fields.get('retry_after') == reset
    assert canary not in str(fields)
    assert fields['note'] == ('the worker was stopped' if reason == 'stopped' else
        'the agent could not start: ' + kind[reason])



from t5_canary_cases import test_live_release_canary_stays_local

from t4_harness import live


def test_created_goal_canary_exemption_is_narrow():
    from t5_canary_cases import assert_canary_only_in_created_goal
    canary = 'goal-canary-control'
    events = [{'event': 'created', 'detail': {'goal': canary}},
              {'event': 'claim', 'detail': {}},
              {'event': 'release', 'detail': {'note': 'harness echo: run failed'}}]
    assert_canary_only_in_created_goal(events, canary)
    for event_index, field in [(0, 'note'), (1, 'note'), (2, 'note')]:
        changed = [{**event, 'detail': dict(event['detail'])} for event in events]
        changed[event_index]['detail'][field] = canary
        with pytest.raises(AssertionError):
            assert_canary_only_in_created_goal(changed, canary)
    with pytest.raises(AssertionError):
        assert_canary_only_in_created_goal([], canary)
    with pytest.raises(AssertionError):
        assert_canary_only_in_created_goal(events[1:], canary)


def test_rendered_canary_exemption_keeps_later_events_checked():
    from t5_canary_cases import assert_rendered_canary_only_in_created
    events = [{'event': event} for event in ('created', 'claim', 'release')]
    clean = 'at actor created goal=canary\nat actor claim\nat actor release reason_code=harness_error\n'
    assert_rendered_canary_only_in_created(events, clean, 'canary')
    with pytest.raises(AssertionError):
        assert_rendered_canary_only_in_created(events, clean.replace('reason_code=harness_error', 'reason_code=harness_error note=canary'), 'canary')
    with pytest.raises(AssertionError):
        assert_rendered_canary_only_in_created(events, '', 'canary')
