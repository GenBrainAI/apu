"""A malformed follow-up is dropped with a value-free event; the valid answer is still delivered.

G095 J15: Haiku added an unasked follow-up whose acceptance was an object, and the
whole turn was refused, discarding a valid answer. A malformed ANSWER stays refused.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import apu.work as worker
from apu.work import WorkError, rolling_envelope
from test_work_rolling import CONVERSATION_QUEUE, Queue, claim, envelope, input_data

MARK = 'model-text-marker-7f3a'
GOOD_FOLLOW = dict(queue='Q', goal='next', acceptance=[{'check': 'ok'}, {'check': 'bad refused', 'known_negative': True}])
BAD_FOLLOWS = [
    dict(queue='Q', goal=MARK, acceptance={'check': MARK}),          # J15: acceptance is an object
    {'goal': MARK},                                                   # missing queue/acceptance
    dict(queue='Q', goal=MARK, acceptance=[], priority=MARK),         # priority not 1-5
    dict(queue='Q', goal=MARK, acceptance=[], instructions=[MARK]),   # text field not text
    dict(queue='Q', goal=MARK, acceptance=[], context_refs=MARK),     # context_refs not a list
    MARK,                                                             # not an object
]


def events(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith('{')]


@pytest.mark.parametrize('bad', BAD_FOLLOWS)
def test_valid_answer_kept_and_malformed_followup_dropped(bad, capsys):
    value = {**envelope(), 'response': 'valid answer', 'followups': [GOOD_FOLLOW, bad]}
    dropped = []
    kept = rolling_envelope(json.dumps(value), dropped=dropped)
    assert kept == {**value, 'followups': [GOOD_FOLLOW]}
    # The envelope check prints nothing: the worker reports a drop once the turn is committed (CSO NIT 1).
    printed = capsys.readouterr().out
    assert printed == ''
    assert len(dropped) == 1
    assert dropped[0][0] == 1 and isinstance(dropped[0][1], str)
    leak = MARK in dropped[0][1] or 'valid answer' in dropped[0][1]
    assert not leak, 'diagnostic carries model text'


@pytest.mark.parametrize('answer', [
    {'response': '', 'followups': [GOOD_FOLLOW], 'compaction': None},
    {'response': 7, 'followups': [GOOD_FOLLOW], 'compaction': None},
    {'followups': [GOOD_FOLLOW], 'compaction': None},
    {'response': 'a', 'followups': {'queue': 'Q'}, 'compaction': None},
    {'response': 'a', 'followups': [GOOD_FOLLOW] * 17, 'compaction': None}])
def test_known_negative_malformed_answer_still_refused(answer):
    with pytest.raises(WorkError):
        rolling_envelope(json.dumps(answer))


def test_worker_commits_valid_answer_without_malformed_followup(monkeypatch, capsys):
    queue = Queue([CONVERSATION_QUEUE, {'goal': claim()}, input_data()])
    queue.queue_path = '/queues/Q'
    releases, commits = [], []
    queue.transition = lambda ref, action, **kw: releases.append((action, kw))
    reply = {**envelope(), 'response': 'valid answer', 'followups': [BAD_FOLLOWS[0]]}
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'execute', lambda *a: {'answer': json.dumps(reply), 'seconds': .01})
    monkeypatch.setattr(worker, 'commit_result', lambda client, goal, body: commits.append(body))
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=2,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    assert worker.work({}, Path('.'), args) == 0
    assert releases == []
    assert len(commits) == 1
    assert commits[0]['response'] == 'valid answer' and commits[0]['followups'] == []
    dropped = [e for e in events(capsys.readouterr().out) if e.get('event') == 'followup_dropped']
    assert [(e['ref'], e['index']) for e in dropped] == [('Q:task', 0)]
