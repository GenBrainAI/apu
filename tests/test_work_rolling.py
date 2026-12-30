"""Deterministic boundary checks, not evidence of runtime queue/model integration."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import apu.work as worker
from apu.work import (WorkError, QueueError, rolling_prompt, rolling_envelope,
                      commit_body, commit_result, generation_fields)


def claim():
    return dict(ref='Q:task', worker='core-1', conversation='Q:thread', claim_generation=3,
                context_refs=['reference'])


def input_data():
    value = dict(goal='task-marker', instructions='task-instruction-marker', brief='brief-marker',
                 constraints='constraint-marker', conversation='Q:thread', revision=4,
                 claim_generation=3, objective='objective-marker',
                 conversation_instructions='conversation-instruction-marker',
                 context={'reference': 'context-marker'}, summary='summary-marker',
                 messages=[{'role': 'user', 'content': 'history-marker'}])
    value['input_chars'] = len(json.dumps(value, ensure_ascii=False, sort_keys=True))
    value['context_budget_chars'] = 64000
    value['compaction_recommended'] = False
    return value


def envelope():
    return dict(response='answer', followups=[], compaction=None)


def receipt(goal, body):
    return dict(commit_id=body['commit_id'], goal=goal['ref'], conversation=goal['conversation'],
                revision=body['expected_revision']+1, claim_generation=body['claim_generation'],
                response=body['response'], state='testing', followups=[], actor=goal['worker'],
                request_sha256=hashlib.sha256(json.dumps(body, sort_keys=True,
                    separators=(',', ':'), ensure_ascii=False).encode()).hexdigest())


def test_complete_input_preserves_each_marker():
    prompt = rolling_prompt(claim(), input_data())
    for marker in ('task', 'task-instruction', 'brief', 'constraint', 'objective',
                   'conversation-instruction', 'context', 'summary', 'history'):
        diagnostic_ok = bool(marker + '-marker' in prompt)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:48'
    diagnostic_ok = bool('requested_by_model' in prompt)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:49'
    diagnostic_ok = bool('compaction recommended: false' in prompt)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:50'


@pytest.mark.parametrize('field', list(input_data()))
def test_missing_input_never_falls_back(field):
    value = input_data()
    del value[field]
    with pytest.raises(WorkError):
        rolling_prompt(claim(), value)


@pytest.mark.parametrize('change', [dict(claim_generation=2), dict(revision=-1),
    dict(context={}), dict(summary={}), dict(messages=[{'role': 'user'}]),
    dict(input_chars=0), dict(context_budget_chars=1), dict(instructions=None)])
def test_malformed_stale_or_over_budget_input_refused(change):
    with pytest.raises(WorkError):
        rolling_prompt(claim(), {**input_data(), **change})


@pytest.mark.parametrize('answer', ['plain response', '{}',
    '{"response":"a","response":"b","followups":[],"compaction":null}',
    json.dumps({**envelope(), 'compaction': {'requested_by_model': False, 'summary': 'x'}}),
    json.dumps({**envelope(), 'compaction': {'summary': 'x'}}),
    json.dumps({**envelope(), 'followups': {}}),
    json.dumps({**envelope(), 'response': ''})])
def test_invalid_model_envelope_refused(answer):
    with pytest.raises(WorkError):
        rolling_envelope(answer)


def test_compaction_is_passed_only_from_model():
    diagnostic_ok = bool(rolling_envelope(json.dumps(envelope()))['compaction'] is None)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:81'
    compact = {'requested_by_model': True, 'summary': 'model-written summary'}
    diagnostic_ok = bool(rolling_envelope(json.dumps({**envelope(), 'compaction': compact}))['compaction'] == compact)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:83'


def test_output_budget(monkeypatch):
    monkeypatch.setattr(worker, 'MAX_OUTPUT_CHARS', 8)
    with pytest.raises(WorkError, match='character safeguard'):
        rolling_envelope(json.dumps(envelope()))


CONVERSATION_QUEUE = {'name': 'Q', 'protocol': 'conversation'}  # GET /queues/Q, read before any claim (G101 T2b)


class Queue:
    def __init__(self, outcomes):
        self.outcomes, self.calls = iter(outcomes), []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_ambiguous_ack_readback_without_republication():
    goal = claim()
    body = commit_body(goal, 4, envelope())
    queue = Queue([QueueError('timeout', ambiguous=True), receipt(goal, body)])
    diagnostic_ok = bool(commit_result(queue, goal, body)['response'] == 'answer')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:108'
    diagnostic_ok = bool([c[0] for c in queue.calls] == ['POST', 'GET'])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:115'


def test_absence_allows_one_identical_retry():
    goal = claim()
    body = commit_body(goal, 4, envelope())
    queue = Queue([QueueError('timeout', ambiguous=True), QueueError('absent', status=404),
                   receipt(goal, body)])
    commit_result(queue, goal, body)
    diagnostic_ok = bool([c[0] for c in queue.calls] == ['POST', 'GET', 'POST'])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:124'
    diagnostic_ok = bool(queue.calls[0][2] == queue.calls[2][2])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:119'


@pytest.mark.parametrize('status', [403, 409])
def test_refusal_never_retries_or_reruns(status):
    queue = Queue([QueueError('refused', status=status)])
    with pytest.raises(QueueError):
        commit_result(queue, claim(), commit_body(claim(), 4, envelope()))
    assert len(queue.calls) == 1


def test_absent_after_second_ambiguous_write_stops():
    queue = Queue([QueueError('timeout', ambiguous=True), QueueError('absent', status=404)] * 2)
    with pytest.raises(WorkError, match='unconfirmed'):
        commit_result(queue, claim(), commit_body(claim(), 4, envelope()))
    assert len(queue.calls) == 4


@pytest.mark.parametrize('change', [dict(response='wrong'), dict(claim_generation=2),
    dict(revision=4), dict(request_sha256='wrong'), dict(followups=[{}])])
def test_receipt_mismatch_refused(change):
    body = commit_body(claim(), 4, envelope())
    with pytest.raises(WorkError, match='receipt mismatch'):
        commit_result(Queue([{**receipt(claim(), body), **change}]), claim(), body)


def test_generation_fences_are_mandatory():
    assert generation_fields(claim()) == {'claim_generation': 3}
    for generation in (None, True, 0, -1, '3'):
        with pytest.raises(WorkError):
            generation_fields({**claim(), 'claim_generation': generation})
    assert generation_fields({'ref': 'Q:legacy'}) == {}


def test_work_serializes_generation_and_releases_on_invalid_model(monkeypatch):
    queue = Queue([CONVERSATION_QUEUE, {'goal': claim()}, input_data()])
    queue.queue_path = '/queues/Q'
    releases = []
    queue.transition = lambda ref, action, **kw: releases.append((ref, action, kw))
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'execute', lambda *a: {'answer': 'not JSON'})
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=2,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    with pytest.raises(WorkError, match='JSON envelope'):
        worker.work({}, Path('.'), args)
    diagnostic_ok = bool(queue.calls[0][:2] == ('GET', '/queues/Q'))  # the protocol is read first (G101 T2b)
    assert diagnostic_ok, 'diagnostic check failed: work() did not read GET /queues/Q first'
    diagnostic_ok = bool(queue.calls[2][1] == '/goals/Q%3Atask/input?claim_generation=3')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:171'
    assert releases[0][2]['claim_generation'] == 3


def test_heartbeat_sends_generation_and_checks_reply(monkeypatch):
    import io
    goal = {**claim(), 'lease_expires': 103}
    beats = []
    class Client:
        def transition(self, ref, action, *, limit=None, **fields):
            beats.append((ref, action, fields))
            return {**goal, 'state': 'in_progress', 'lease_expires': 110}
    class Proc:
        returncode = 0
        pid = 41001
        def __init__(self, *args, **kwargs):
            self.stdin = io.BytesIO()
            self.polls = iter([None, 0, 0])
            kwargs['stdout'].write(json.dumps({'answer': 'ok'}).encode())
            kwargs['stdout'].flush()
        def poll(self):
            return next(self.polls)
    times = iter([0, 2])
    monkeypatch.setattr(worker, '_require_child_ownership', lambda: None)
    completions = iter([None, b'0'])
    monkeypatch.setattr(worker, '_completion', lambda fd: next(completions))
    monkeypatch.setattr(worker, 'stop_child', lambda proc: None)
    monkeypatch.setattr(worker.subprocess, 'Popen', Proc)
    monkeypatch.setattr(worker.time, 'time', lambda: 100)
    monkeypatch.setattr(worker.time, 'monotonic', lambda: next(times))
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    diagnostic_ok = bool(worker.execute({}, Path('.'), 'test', 'prompt', Client(), goal, 1, 20)['answer'] == 'ok')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:191'
    assert beats == [('Q:task', 'heartbeat', {'claim_generation': 3})]


class RevisionQueue:
    queue_path = '/queues/Q'
    def __init__(self, conflicts):
        self.conflicts = list(conflicts)
        self.revision = 4
        self.bodies = []
        self.transitions = []
    def request(self, method, path, body=None):
        if method == 'GET' and path == self.queue_path:
            return {'name': 'Q', 'protocol': 'conversation'}  # work() reads the protocol first (G101 T2b)
        if path.endswith('/claim'):
            return {'goal': claim()}
        if '/input?' in path:
            value = input_data()
            value['revision'] = self.revision
            value['summary'] = 'fresh-marker-' + str(self.revision)
            value['input_chars'] = len(json.dumps({k: v for k, v in value.items()
                if k not in ('input_chars', 'context_budget_chars', 'compaction_recommended')},
                ensure_ascii=False, sort_keys=True))
            return value
        self.bodies.append(body)
        if self.conflicts:
            self.revision += 1
            raise self.conflicts.pop(0)
        return receipt(claim(), body)
    def transition(self, ref, action, *, limit=None, **fields):
        self.transitions.append((action, fields))
        return {**claim(), 'state': 'in_progress', 'lease_expires': worker.time.time() + 100}


def run_revision_worker(monkeypatch, queue):
    prompts = []
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    def execute(*args):
        prompts.append(args[3])
        return {'answer': json.dumps({**envelope(), 'response': 'answer-' + str(len(prompts))}),
                'seconds': 1}
    monkeypatch.setattr(worker, 'execute', execute)
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=2,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    return prompts, lambda: worker.work({}, Path('.'), args)


def test_revision_conflict_reruns_fresh_input_and_new_commit(monkeypatch):
    queue = RevisionQueue([QueueError('conflict', status=409, error='RevisionConflict', current_revision=5)])
    prompts, run = run_revision_worker(monkeypatch, queue)
    assert run() == 0
    assert len(prompts) == 2
    diagnostic_ok = bool('fresh-marker-4' in prompts[0] and 'fresh-marker-5' in prompts[1])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:241'
    diagnostic_ok = bool(queue.bodies[0]['commit_id'] != queue.bodies[1]['commit_id'])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:251'
    diagnostic_ok = bool([b['response'] for b in queue.bodies] == ['answer-1', 'answer-2'])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:243'
    assert queue.transitions == [('heartbeat', {'claim_generation': 3})]


@pytest.mark.parametrize('error,status,revision', [('Conflict',409,5), ('Forbidden',403,5),
    ('RevisionConflict',409,None), ('RevisionConflict',409,4)])
def test_other_refusals_never_reexecute(monkeypatch, error, status, revision):
    queue = RevisionQueue([QueueError('conversation revision conflict', status=status,
                                     error=error, current_revision=revision)])
    prompts, run = run_revision_worker(monkeypatch, queue)
    with pytest.raises(QueueError):
        run()
    assert len(prompts) == 1
    assert queue.transitions == []


def test_revision_retries_bounded_and_exhaustion_releases(monkeypatch):
    queue = RevisionQueue([QueueError('conflict', status=409, error='RevisionConflict',
                                      current_revision=n) for n in (5, 6, 7)])
    prompts, run = run_revision_worker(monkeypatch, queue)
    with pytest.raises(WorkError, match='retry limit exhausted'):
        run()
    assert len(prompts) == 3
    assert [a for a, _ in queue.transitions] == ['heartbeat', 'heartbeat', 'release']
    assert all(fields['claim_generation'] == 3 for _, fields in queue.transitions)


def test_ambiguous_commit_never_becomes_model_retry():
    queue = Queue([QueueError('timeout', ambiguous=True), QueueError('absent', status=404),
                   QueueError('conflict', status=409, error='RevisionConflict', current_revision=5)])
    with pytest.raises(WorkError, match='after ambiguous write') as caught:
        commit_result(queue, claim(), commit_body(claim(), 4, envelope()))
    diagnostic_ok = bool(not isinstance(caught.value, QueueError))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:285'


def test_http_conflict_uses_machine_fields_not_detail(tmp_path):
    import io
    from urllib.error import HTTPError
    token = tmp_path / 'token'
    token.write_text('synthetic-credential')
    client = worker.QueueClient('http://127.0.0.1/queues/Q', str(token))
    def fail(*args, **kwargs):
        raise HTTPError('x', 409, '', {}, io.BytesIO(json.dumps({
            'error': 'RevisionConflict', 'current_revision': 8,
            'detail': 'arbitrary human wording'}).encode()))
    client.opener.open = fail
    with pytest.raises(QueueError) as caught:
        client.request('POST', '/goals/Q%3Atask/commit', {})
    diagnostic_ok = bool(caught.value.error == 'RevisionConflict')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:301'
    diagnostic_ok = bool(caught.value.current_revision == 8)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:302'
    diagnostic_ok = bool(caught.value.status == 409)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work_rolling.py:303'


def test_single_json_fence_accepted():
    assert rolling_envelope(' \n```json\n' + json.dumps(envelope()) + '\n```\n') == envelope()


@pytest.mark.parametrize('wrapper', [
    '```json\n{}\n```\n```json\n{}\n```',
    '```json\n{}\n```\ntrailing prose',
    'intro\n```json\n{}\n```',
    '```python\n{}\n```',
    '```\n{}\n```',
])
def test_only_one_surrounding_json_fence(wrapper):
    with pytest.raises(WorkError):
        rolling_envelope(wrapper.replace('{}', json.dumps(envelope())))


def test_fenced_envelope_keeps_duplicate_key_refusal():
    with pytest.raises(WorkError):
        rolling_envelope('```json\n{"response":"a","response":"b","followups":[],"compaction":null}\n```')


def test_recommended_compaction_and_followup_contract():
    prompt = rolling_prompt(claim(), {**input_data(), 'compaction_recommended': True})
    assert 'MUST request compaction' in prompt
    assert 'each follow-up goal and its instructions verbatim' in prompt
    assert 'known_negative' in prompt
    assert '"check"' in prompt
    assert 'compaction only when you judge it needed' not in prompt


@pytest.mark.parametrize('recommended,repair', [(True, False), (True, True), (False, False)])
def test_recommended_compaction_null_is_retried_before_commit(monkeypatch, recommended, repair):
    """Fake model and queue expose publication, retry reason and bounded failure."""
    data = {**input_data(), 'compaction_recommended': recommended}
    queue = Queue([CONVERSATION_QUEUE, {'goal': claim()}, data])
    queue.queue_path = '/queues/Q'
    releases, prompts, commits = [], [], []
    queue.transition = lambda ref, action, **kw: releases.append((action, kw))
    compact = {'requested_by_model': True, 'summary': 'model-written repair'}

    def model(*args):
        prompts.append(args[3])
        answer = envelope()
        if repair and len(prompts) == 2:
            answer = {**answer, 'response': 'repaired answer', 'compaction': compact}
        return {'answer': json.dumps(answer), 'seconds': .01}

    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'execute', model)
    monkeypatch.setattr(worker, 'commit_result', lambda client, goal, body: commits.append(body))
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=2,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    if recommended and not repair:
        with pytest.raises(WorkError, match='compaction'):
            worker.work({}, Path('.'), args)
        assert commits == []
        assert releases == [('release', {'note': 'APU execution stopped without result', 'reason_code': 'harness_error', 'claim_generation': 3})]
    else:
        assert worker.work({}, Path('.'), args) == 0
        assert len(commits) == 1
        assert commits[0]['compaction'] == (compact if repair else None)
        assert commits[0]['response'] == ('repaired answer' if repair else 'answer')
        assert releases == []
    assert len(prompts) == (2 if recommended else 1)
    if recommended:
        assert prompts[1].startswith(prompts[0])
        reason = prompts[1][len(prompts[0]):]
        assert 'compaction' in reason and 'null' in reason and 'recommended' in reason
        assert 'requested_by_model' in reason and 'summary' in reason


@pytest.mark.parametrize('original_lease', [103, 200], ids=['renewal-required', 'original-still-valid'])
def test_compaction_retry_keeps_renewed_lease(monkeypatch, original_lease):
    """Run real execute twice; virtual time crosses the first claim's expiry."""
    import io
    clock = [100.0]
    goal = {**claim(), 'lease_expires': original_lease}
    compact = {'requested_by_model': True, 'summary': 'model repair'}
    queue = Queue([CONVERSATION_QUEUE, {'goal': goal}, {**input_data(), 'compaction_recommended': True}])
    queue.queue_path = '/queues/Q'
    transitions, commits, children = [], [], []

    def transition(ref, action, *, limit=None, **fields):
        transitions.append((action, fields))
        return {**goal, 'state': 'in_progress', 'lease_expires': clock[0] + 100}

    class Proc:
        def __init__(self, *args, **kwargs):
            self.stdin = io.BytesIO()
            children.append(self)
            answer = envelope()
            if len(children) == 2:
                answer = {**answer, 'compaction': compact}
            kwargs['stdout'].write(json.dumps({'answer': json.dumps(answer), 'seconds': 4}).encode())
            kwargs['stdout'].flush()

    completions = iter([(102, None), (104, b'0'), (104, b'0')])

    def completion(fd):
        clock[0], result = next(completions)
        return result

    queue.transition = transition
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'commit_result', lambda client, claim, body: commits.append(body))
    monkeypatch.setattr(worker, '_require_child_ownership', lambda: None)
    monkeypatch.setattr(worker, '_completion', completion)
    monkeypatch.setattr(worker, 'stop_child', lambda proc: None)
    monkeypatch.setattr(worker.subprocess, 'Popen', Proc)
    monkeypatch.setattr(worker.time, 'time', lambda: clock[0])
    monkeypatch.setattr(worker.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=20,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    assert worker.work({}, Path('.'), args) == 0
    assert len(children) == 2
    assert transitions == [('heartbeat', {'claim_generation': 3})]
    assert len(commits) == 1
    assert commits[0]['compaction'] == compact
