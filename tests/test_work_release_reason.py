"""A goal the worker cannot run is released with the reason, so `apu watch` and `apu goal logs` show it."""
import io
import json

import pytest

from apu import work
from apu.work import ExecutionRefused, WorkError


@pytest.mark.parametrize('exc,note,code', [
    (ExecutionRefused('repos[0].url: not reachable'),
     'the agent could not start: repos[0].url: not reachable', 'harness_error'),
    (KeyboardInterrupt(), 'the worker was stopped', 'stopped'),
    (WorkError('task execution timed out'), 'APU execution timed out without result', 'timeout'),
    (WorkError('task execution failed; no result submitted'), 'APU execution stopped without result', 'harness_error'),
])
def test_release_reason(exc, note, code):
    assert work._release_reason(exc) == (note, code)


def test_refusal_reason_is_read_from_the_child_and_capped():
    out = io.BytesIO(json.dumps({'error': 'x' * 1000}).encode())
    assert work._refusal_reason(out) == 'x' * work.MAX_REASON_CHARS


@pytest.mark.parametrize('raw', [b'', b'not json', b'{"answer": "a"}', b'{"error": ""}', b'{"error": 3}'])
def test_unreadable_refusal_has_a_fixed_reason(raw):
    assert work._refusal_reason(io.BytesIO(raw)) == 'the agent could not start'


@pytest.mark.parametrize('raw,shown', [
    ('repos[0].url: cannot clone https://u:ghp_abc123@github.com/o/r.git: fatal: repository '
     "'https://u:ghp_abc123@github.com/o/r.git/' not found",
     'repos[0].url: cannot clone https://[redacted]@github.com/o/r.git: fatal: repository '
     "'https://[redacted]@github.com/o/r.git/' not found"),
    ('harness claude-code: exit 1, no JSON answer: the agent printed sk-ant-secret here',
     'harness claude-code: exit 1, no JSON answer'),
    ('harness claude-code: error_during_execution: anything the model wrote',
     'harness claude-code: error_during_execution'),
    ('files[0].src: bad token github_pat_11ABCDEF', 'files[0].src: bad token [redacted]'),
    ('secrets[0] (K): value ' + 'a' * 60, 'secrets[0] (K): value [redacted]'),
    ('repos[0].url: not reachable', 'repos[0].url: not reachable'),
])
def test_safe_reason_hides_credentials_and_harness_output(raw, shown):
    assert work.safe_reason(raw) == shown
