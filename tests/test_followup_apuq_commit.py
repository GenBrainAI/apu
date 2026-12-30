"""A follow-up the real APUQ would refuse is dropped by APU, so the valid answer is COMMITTED (secrev on #122).

APUQ's commit refuses the whole turn ("one refused follow-up rolls back all") for any follow-up that fails its
own rules, and APU then releases the goal: the answer is lost. These tests commit through the pinned APUQ's real
HTTP app on 127.0.0.1, with APU's real QueueClient and work loop; only the model run is a stub.
"""
import hashlib
import json
from pathlib import Path
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

import apu.work as worker  # noqa: E402

ACCEPTANCE = [{'check': 'the next stage answers'}, {'check': 'a stranger is refused', 'known_negative': True}]
IDENTITIES = ('owner', 'verifier', 'w/1')
MARK = 'model-text-marker-5c1e'


def valid_followup():
    return {'queue': 'rolling', 'goal': 'next stage', 'acceptance': ACCEPTANCE, 'size': 'S',
            'assignee': 'w/2', 'verifier': 'verifier'}


# secrev's five shapes (review 7f254cf9), the J15 dict shape, and a verifier of the assignee's own APU type.
REFUSED_BY_APUQ = {
    'acceptance-without-known-negative': {'acceptance': [{'check': MARK, 'known_negative': False}]},
    'acceptance-of-strings': {'acceptance': [MARK, MARK]},
    'acceptance-empty': {'acceptance': []},
    'size-word': {'size': 'medium'},
    'queue-not-an-identifier': {'queue': 'Rolling Queue!'},
    'acceptance-object-j15': {'acceptance': {'check': MARK}},
    'verifier-is-assignee-type': {'assignee': 'w/2', 'verifier': 'w/3'},
}


@pytest.fixture(scope='module')
def apuq(tmp_path_factory):
    # Imported here, not at module level: under the Windows collect projection uvicorn's import reaches msvcrt.
    # APU pins apuq[http], so a missing server is a failure (ImportError), never a skip.
    import uvicorn
    from apuq.http import create_app

    root = tmp_path_factory.mktemp('apuq')
    secrets = {name: 'test-credential-' + hashlib.sha256(name.encode()).hexdigest()[:48] for name in IDENTITIES}
    app = create_app(str(root / 'queue.db'),
                     {hashlib.sha256(value.encode()).hexdigest(): name for name, value in secrets.items()})
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{port}'
    files = {}
    for name, value in secrets.items():
        files[name] = root / (name.replace('/', '-') + '.cred')
        files[name].write_text(value)
        files[name].chmod(0o600)

    def api(method, path, identity='owner', body=None):
        request = urllib.request.Request(base + path, method=method,
            headers={'Authorization': 'Bearer ' + secrets[identity], 'Content-Type': 'application/json'},
            data=None if body is None else json.dumps(body).encode())
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as refusal:
            response = refusal
        with response:
            return response.status, json.load(response)

    deadline = time.monotonic() + 30
    while True:
        try:
            if api('GET', '/whoami')[1].get('identity') == 'owner':
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError('APUQ test server did not start')
        time.sleep(.05)
    yield SimpleNamespace(base=base, api=api, files=files)
    server.should_exit = True
    thread.join(10)


def one_turn(apuq, monkeypatch, capsys, followups, *, compaction_retry=False, response='the valid answer'):
    """A fresh queue and conversation, one APU work turn whose model reply carries ``followups``.
    Returns (rc or the raised exception, the conversation after, the queue's goals after, events printed)."""
    one_turn.count = getattr(one_turn, 'count', 0) + 1
    queue = f'rolling{one_turn.count}'   # a queue per case: a goal left over by one case is never claimed by the next
    followups = [{**f, 'queue': queue} if f.get('queue') == 'rolling' else f for f in followups]
    status, _ = apuq.api('POST', '/queues', body={'name': queue, 'apu_type': 'w', 'protocol': 'conversation'})
    assert status == 201
    assert apuq.api('POST', f'/queues/{queue}/grants', body={'principal': 'verifier', 'right': 'verify'})[0] == 201
    name = 'chain'
    status, _ = apuq.api('POST', f'/queues/{queue}/conversations', body={
        'id': name, 'objective': 'objective', 'instructions': 'instructions', 'context': {'ref': 'context'},
        'messages': [{'role': 'user', 'content': 'question'}], 'required_markers': [], 'context_budget_chars': 20000})
    assert status == 201
    status, goal = apuq.api('POST', f'/queues/{queue}/goals', body={
        'goal': 'answer the question', 'conversation': f'{queue}:{name}', 'context_refs': ['ref'],
        'assignee': 'w/1', 'verifier': 'verifier', 'acceptance': ACCEPTANCE, 'size': 'S'})
    assert status == 201
    replies = []
    if compaction_retry:   # the first reply omits a recommended compaction and is retried before any commit
        replies.append({'response': 'first try', 'followups': followups, 'compaction': None})
    replies.append({'response': response, 'followups': followups, 'compaction': None})
    calls = []

    def model(*a):   # past the scripted replies the model repeats its last one (the follow-up repair turn)
        calls.append(1)
        return {'answer': json.dumps(replies[min(len(calls), len(replies)) - 1]), 'seconds': .01}
    monkeypatch.setattr(worker, 'execute', model)
    if compaction_retry:
        real_request = worker.QueueClient.request

        def recommend(self, method, path, data=None, **kw):
            value = real_request(self, method, path, data, **kw)
            if '/input?' in path:
                value['compaction_recommended'] = True
            return value
        monkeypatch.setattr(worker.QueueClient, 'request', recommend)
        replies[-1]['compaction'] = {'requested_by_model': True, 'summary': 'summary of the turn'}
    args = SimpleNamespace(poll_interval=.05, heartbeat_interval=5, task_timeout=30, idle_timeout=1, max_tasks=1,
                           legacy_goals=False, queue=apuq.base + '/queues/' + queue, token_file=str(apuq.files['w/1']),
                           harness='test')
    try:
        outcome = worker.work({}, Path('.'), args)
    except worker.WorkError as refused:
        outcome = refused
    assert len(calls) <= len(replies) + 1, 'more than one repair turn'   # #132 CSO N2
    conversation = apuq.api('GET', f'/queues/{queue}/conversations/{name}')[1]
    goals = apuq.api('GET', f'/queues/{queue}/goals')[1]['goals']
    children = [g for g in goals if g.get('origin') == goal['ref']]
    printed = capsys.readouterr().out
    events = [json.loads(line) for line in printed.splitlines() if line.startswith('{')]
    return outcome, conversation, children, events, printed


def committed(conversation):
    return conversation.get('revision') == 1


@pytest.mark.parametrize('shape', sorted(REFUSED_BY_APUQ))
def test_answer_is_committed_and_a_followup_apuq_refuses_is_dropped(apuq, monkeypatch, capsys, shape):
    bad = {**valid_followup(), **REFUSED_BY_APUQ[shape]}
    outcome, conversation, children, events, printed = one_turn(apuq, monkeypatch, capsys, [bad])
    ok = bool(outcome == 0 and committed(conversation))
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:answer-committed'
    ok = bool(children == [])
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:no-child-goal'
    dropped = [e for e in events if e.get('event') == 'followup_dropped']
    ok = bool(len(dropped) == 1 and dropped[0].get('index') == 0 and isinstance(dropped[0].get('reason'), str))
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:dropped-event'
    ok = bool(MARK not in printed and 'the valid answer' not in printed)
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:value-free-event'


def test_control_a_valid_followup_is_committed_with_its_child(apuq, monkeypatch, capsys):
    outcome, conversation, children, events, _ = one_turn(apuq, monkeypatch, capsys, [valid_followup()])
    ok = bool(outcome == 0 and committed(conversation) and len(children) == 1)
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:control-child'
    ok = bool(not [e for e in events if e.get('event') == 'followup_dropped'])
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:control-no-drop'


def test_a_dropped_followup_is_reported_once_for_the_accepted_turn_only(apuq, monkeypatch, capsys):
    """CSO NIT 1 on #122: a compaction retry re-reads the model; the drop is reported once, for the turn
    that is committed, not for the refused first try."""
    bad = {**valid_followup(), **REFUSED_BY_APUQ['acceptance-empty']}
    outcome, conversation, children, events, _ = one_turn(apuq, monkeypatch, capsys, [bad], compaction_retry=True)
    ok = bool(outcome == 0 and committed(conversation) and children == [])
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:retry-committed'
    kinds = [e.get('event') for e in events]
    ok = bool(kinds.count('followup_dropped') == 1
              and kinds.index('followup_dropped') < kinds.index('submitted'))
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:dropped-once'


# NIT sweep item 1 (secrev spec ea788f25): APUQ refuses a lone UTF-16 surrogate in ANY stored follow-up field
# (conversations.encodable), so APU must drop such a follow-up too, or the whole commit is refused.
SURROGATE_FOLLOWUPS = {
    'goal': {'goal': 'Choose \ud800 a number.'},
    'acceptance-check': {'acceptance': [{'check': 'x\ud800', 'known_negative': True}]},
    'context-ref': {'context_refs': ['a\ud800']},
}


@pytest.mark.parametrize('shape', sorted(SURROGATE_FOLLOWUPS))
def test_a_followup_with_a_lone_surrogate_is_dropped_and_the_answer_committed(apuq, monkeypatch, capsys, shape):
    bad = {**valid_followup(), **SURROGATE_FOLLOWUPS[shape]}
    outcome, conversation, children, events, _ = one_turn(apuq, monkeypatch, capsys, [bad])
    ok = bool(outcome == 0 and committed(conversation) and children == [])
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:surrogate-committed'
    kinds = [e.get('event') for e in events]
    ok = bool(kinds.count('followup_dropped') == 1)
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:surrogate-dropped-once'


def test_known_negative_a_surrogate_in_the_response_still_refuses_the_turn(apuq, monkeypatch, capsys):
    """The envelope rule is unchanged: only a follow-up is dropped; a bad response is never committed."""
    outcome, conversation, children, _, _ = one_turn(apuq, monkeypatch, capsys, [valid_followup()],
                                                     response='bad \ud800 answer')
    ok = bool(not committed(conversation) and children == [])
    assert ok, 'diagnostic check failed: tests/test_followup_apuq_commit.py:surrogate-response-refused'
