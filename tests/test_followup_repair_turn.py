"""A refused follow-up gets ONE repair turn before it is dropped (G095 J15, Mac 2026-11-28).

Haiku wrote a follow-up's acceptance as an object, copying the prompt's own object example; the
follow-up was dropped and the conversation chain stopped. The prompt now shows acceptance as an
array, and the model is asked once to correct a refused follow-up, quoting only APU's constant reason.
"""
import json

import pytest
from pathlib import Path
from types import SimpleNamespace

import apu.work as worker
from test_followup_malformed_dropped import BAD_FOLLOWS, GOOD_FOLLOW, MARK, events
from test_work_rolling import CONVERSATION_QUEUE, Queue, claim, envelope, input_data


def run_worker(monkeypatch, replies, data=None, raises=None):
    queue = Queue([CONVERSATION_QUEUE, {'goal': claim()}, data or input_data(), {'goal': claim()}, input_data()])
    queue.queue_path = '/queues/Q'
    releases, commits, prompts = [], [], []
    queue.transition = lambda ref, action, **kw: releases.append((action, kw))
    answers = iter(replies)

    def execute(spec, base, harness, prompt, *rest):
        prompts.append(prompt)
        reply = next(answers)
        if isinstance(reply, Exception):
            raise reply
        return {'answer': json.dumps(reply), 'seconds': .01}
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'execute', execute)
    monkeypatch.setattr(worker, 'commit_result', lambda client, goal, body: commits.append(body))
    args = SimpleNamespace(poll_interval=.1, heartbeat_interval=1, task_timeout=2,
        idle_timeout=1, max_tasks=1, legacy_goals=False, queue='test', token_file='test', harness='test')
    if raises:
        with pytest.raises(raises):
            worker.work({}, Path('.'), args)
        return commits, prompts, queue
    assert worker.work({}, Path('.'), args) == 0
    assert releases == []
    return commits, prompts


def test_a_refused_followup_is_repaired_in_one_more_turn(monkeypatch, capsys):
    bad = {**envelope(), 'response': 'first answer', 'followups': [BAD_FOLLOWS[0]]}
    good = {**envelope(), 'response': 'repaired answer', 'followups': [GOOD_FOLLOW]}
    commits, prompts = run_worker(monkeypatch, [bad, good])
    assert len(prompts) == 2
    assert 'follow-up 0: followup malformed' in prompts[1] and 'Nothing has been committed' in prompts[1]
    repair = prompts[1][len(prompts[0]):]
    assert MARK not in repair and 'first answer' not in repair, 'repair note carries model text'
    assert len(commits) == 1 and commits[0]['followups'] == [GOOD_FOLLOW]
    assert commits[0]['response'] == 'repaired answer'
    assert not [e for e in events(capsys.readouterr().out) if e.get('event') == 'followup_dropped']


def test_known_negative_still_refused_after_repair_is_dropped_and_reported(monkeypatch, capsys):
    bad = {**envelope(), 'response': 'valid answer', 'followups': [BAD_FOLLOWS[0]]}
    commits, prompts = run_worker(monkeypatch, [bad, bad])
    assert len(prompts) == 2   # exactly one repair turn, never a loop
    assert len(commits) == 1 and commits[0]['followups'] == []
    dropped = [e for e in events(capsys.readouterr().out) if e.get('event') == 'followup_dropped']
    assert [(e['ref'], e['index']) for e in dropped] == [('Q:task', 0)]


def test_a_good_turn_costs_one_model_call(monkeypatch):
    good = {**envelope(), 'response': 'answer', 'followups': [GOOD_FOLLOW]}
    commits, prompts = run_worker(monkeypatch, [good])
    assert len(prompts) == 1 and commits[0]['followups'] == [GOOD_FOLLOW]


def test_the_prompt_shows_acceptance_as_an_array():
    prompt = worker.rolling_prompt(claim(), input_data())
    assert '"acceptance": [{"check"' in prompt


J15_SHAPE = dict(queue='Q', goal=MARK, acceptance={'check': MARK, 'known_negative': True})   # what haiku wrote on the Mac


def test_the_exact_j15_object_shape_is_repaired(monkeypatch, capsys):
    bad = {**envelope(), 'response': 'first answer', 'followups': [J15_SHAPE]}
    good = {**envelope(), 'response': 'repaired answer', 'followups': [GOOD_FOLLOW]}
    commits, prompts = run_worker(monkeypatch, [bad, good])
    assert len(prompts) == 2 and commits[0]['followups'] == [GOOD_FOLLOW]
    assert MARK not in prompts[1][len(prompts[0]):]


def _kept_first_answer(capsys, commits, prompts):
    assert len(prompts) == 2
    assert len(commits) == 1 and commits[0]['response'] == 'first answer' and commits[0]['followups'] == []
    seen = events(capsys.readouterr().out)
    assert [(e['ref'], e['index']) for e in seen if e.get('event') == 'followup_dropped'] == [('Q:task', 0)]
    failed = [e for e in seen if e.get('event') == 'followup_repair_failed']
    assert len(failed) == 1 and MARK not in json.dumps(failed)
    return failed[0]


def test_a_failed_repair_turn_keeps_the_valid_first_answer(monkeypatch, capsys):
    """#132 CSO B1: the repair turn is optional; its failure must not lose the answer #122 guarantees."""
    bad = {**envelope(), 'response': 'first answer', 'followups': [J15_SHAPE]}
    commits, prompts = run_worker(monkeypatch, [bad, {'not': 'an envelope'}])   # releases == [] asserted inside
    assert _kept_first_answer(capsys, commits, prompts)['reason'] == 'WorkError'


def test_a_repair_turn_that_drops_a_recommended_compaction_keeps_the_first_answer(monkeypatch, capsys):
    data = {**input_data(), 'compaction_recommended': True}
    compaction = {'requested_by_model': True, 'summary': 'summary of the turn'}
    bad = {**envelope(), 'response': 'first answer', 'followups': [J15_SHAPE], 'compaction': compaction}
    lost = {**envelope(), 'response': 'repaired answer', 'followups': [GOOD_FOLLOW], 'compaction': None}
    commits, prompts = run_worker(monkeypatch, [bad, lost], data)
    _kept_first_answer(capsys, commits, prompts)
    assert commits[0]['compaction'] == compaction


@pytest.mark.parametrize('refusal', ['supervisor group cleanup refused', 'supervisor ownership lost; cleanup unconfirmed'])
def test_a_supervision_refusal_in_the_repair_turn_stops_the_worker(monkeypatch, capsys, refusal):
    """#132 CSO B2: the harness group may still be running, so the worker must not commit and claim the next goal."""
    bad = {**envelope(), 'response': 'first answer', 'followups': [J15_SHAPE]}
    commits, prompts, queue = run_worker(monkeypatch, [bad, worker.SupervisionError(refusal)],
                                         raises=worker.SupervisionError)
    assert len(prompts) == 2 and commits == []
    assert len(queue.calls) == 3   # the protocol read, the claim and its input only: no second claim
    seen = events(capsys.readouterr().out)
    assert not [e for e in seen if e.get('event') in ('followup_repair_failed', 'submitted')]


def test_every_supervisor_refusal_is_a_supervision_error():
    """B2: the repair turn re-raises by type, so each supervisor message must carry it."""
    source = Path(worker.__file__).read_text()
    assert "raise WorkError('supervisor" not in source and "raise WorkError('non-reaping" not in source
    assert issubclass(worker.SupervisionError, worker.WorkError)   # callers that catch WorkError still see it
