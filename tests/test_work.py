"""Worker boundary controls; deterministic tests do not certify the rolling cycle."""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
import io

import pytest

from apu.work import NoRedirect, QueueClient, WorkError, legacy_prompt, work


def client(tmp_path):
    path = tmp_path / 'credential'
    path.write_text('synthetic-worker-credential')
    return QueueClient('http://127.0.0.1:1234/queues/Q', str(path))


@pytest.mark.parametrize('url', ['http://remote.example/queues/Q',
                                 'https://user:password@example.com/queues/Q',
                                 'https://example.com/queues/Q?token=x',
                                 'https://example.com/queues/Q#x',
                                 'https://example.com/not-a-queue'])
def test_bad_destination_rejected_before_token_read(url):
    with pytest.raises(WorkError, match='--queue'):
        QueueClient(url, '/does/not/exist')


def test_redirect_never_forwards_credential():
    assert NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other') is None


def test_http_error_redacts_credential_but_names_grant(tmp_path):
    c = client(tmp_path)
    def fail(*a, **kw):
        raise HTTPError('x', 403, 'Forbidden', {}, io.BytesIO(json.dumps({
            'detail': 'missing grant: write; synthetic-worker-credential'}).encode()))
    c.opener.open = fail
    with pytest.raises(WorkError) as caught:
        c.request('POST', '/queues/Q/claim', {})
    diagnostic_ok = bool('missing grant: write' in str(caught.value))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work.py:41'
    diagnostic_ok = bool('synthetic-worker-credential' not in str(caught.value))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work.py:42'


def test_transport_failure_has_unknown_outcome_not_empty_queue(tmp_path):
    c = client(tmp_path)
    def fail(*a, **kw):
        raise URLError('synthetic-worker-credential')
    c.opener.open = fail
    with pytest.raises(WorkError, match='outcome may be unknown') as caught:
        c.request('POST', '/queues/Q/claim', {})
    diagnostic_ok = bool('synthetic-worker-credential' not in str(caught.value))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work.py:52'


def test_legacy_input_is_explicit_and_preserves_basic_fields():
    data = {'goal': 'task-marker', 'brief': 'brief-marker', 'constraints': 'instruction-marker',
            'acceptance': [{'check': 'check-marker'}]}
    text = legacy_prompt(data)
    assert all(marker in text for marker in ('task-marker', 'brief-marker', 'instruction-marker', 'check-marker'))
    with pytest.raises(WorkError, match='rolling protocol'):
        legacy_prompt({**data, 'conversation_id': 'conversation-1'})


def args(**kwargs):
    return SimpleNamespace(poll_interval=.1, heartbeat_interval=30, task_timeout=300,
                           idle_timeout=1, max_tasks=0, legacy_goals=False, **kwargs)


def test_no_implicit_brief_only_fallback():
    with pytest.raises(WorkError, match='--queue: required'):
        work({}, Path('.'), args())


@pytest.mark.parametrize('value', [float('nan'), float('inf'), 0, -1])
def test_unbounded_invalid_timeouts_refused(value):
    options = args()
    options.task_timeout = value
    with pytest.raises(WorkError, match='task-timeout'):
        work({}, Path('.'), options)


def test_legacy_schema_additions_do_not_require_rolling_mode():
    goal = {'goal': 'basic-task', 'conversation': None, 'context_revision': None, 'context_refs': []}
    diagnostic_ok = bool('basic-task' in legacy_prompt(goal))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_work.py:84'
    for update in ({'conversation': ''}, {'context_revision': 0}, {'context_refs': ['required']}):
        with pytest.raises(WorkError, match='rolling protocol'):
            legacy_prompt({**goal, **update})
