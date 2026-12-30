"""A-T5 after #166: a failed claude-code turn's bounded excerpt reaches this machine's worker stderr and presence
record, and never a release field (the #154 merged FULL red at d2a8275e: t5_canary_cases.py:65).

The child sends it as the optional "local" key of its one refusal record; the parent keeps it on ExecutionRefused.local.
Non-live: a real supervisor child (work.execute) runs a stub `claude` that prints the canary to stderr and exits 1.
"""
import io
import json
import os
import secrets
import time
from types import SimpleNamespace

import pytest

from apu import work, workerproc, workers


def stub_claude(tmp_path, monkeypatch, canary):
    stubs = tmp_path / 'bin'
    stubs.mkdir()
    stub = stubs / 'claude'
    stub.write_text('#!/bin/sh\nprintf "%s\\n" ' + canary + ' >&2\nexit 1\n')
    stub.chmod(0o755)
    monkeypatch.setenv('PATH', str(stubs) + ':' + os.defpath)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('APU_CACHE', str(tmp_path / 'cache'))
    (tmp_path / 'home').mkdir(mode=0o700)


def refused_by_real_child(tmp_path, monkeypatch, canary):
    stub_claude(tmp_path, monkeypatch, canary)
    spec = {'name': 'fixture', 'repos': [], 'harness': {'name': 'claude-code'}}
    goal = {'ref': 'q:1', 'worker': 'w', 'claim_generation': 1, 'lease_expires': time.time() + 60}
    with pytest.raises(work.ExecutionRefused) as caught:
        work.execute(spec, tmp_path, None, 'x', None, goal, 30, 30)
    return caught.value


def worker_main(monkeypatch, tmp_path, exc):
    records = []
    monkeypatch.setattr(workerproc.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(workers, 'agent_file', lambda _: (tmp_path / 'agent.yaml', {}))
    monkeypatch.setattr(workerproc.local, 'worker_dir', lambda *a, **kw: tmp_path)
    monkeypatch.setattr(workerproc.local, 'take_lock',
                        lambda *a: os.open(tmp_path / 'lock', os.O_CREAT | os.O_RDWR, 0o600))
    monkeypatch.setattr(workerproc.local, 'process_start', lambda _: 'start')
    monkeypatch.setattr(workerproc.local, 'write_presence', lambda q, n, r: records.append(dict(r)))
    monkeypatch.setattr(workerproc.client, 'resolve_target', lambda: 'http://127.0.0.1:1')
    monkeypatch.setattr(workerproc, 'read_credential', lambda _: None)
    monkeypatch.setattr(workerproc, 'QueueClient',
                        lambda *a, **kw: SimpleNamespace(origin='http://127.0.0.1:1', queue_path='/queues/q'))

    def fail(*a):
        raise exc
    monkeypatch.setattr(workerproc, 'work', fail)
    code = workerproc.main(['--queue', 'q', '--identity', 'q-w1', '--agent', 'agent.yaml', '--credential-fd', '3'])
    return code, records


def test_claude_failure_excerpt_reaches_worker_stderr_never_release(monkeypatch, tmp_path, capsys):
    canary = 'canary-' + secrets.token_hex(8)
    exc = refused_by_real_child(tmp_path, monkeypatch, canary)
    capsys.readouterr()
    code, records = worker_main(monkeypatch, tmp_path, exc)
    err = capsys.readouterr().err
    diagnostic_ok = bool(code == 1)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    # The failure the #154 FULL met: the worker's stderr had only the safe label.
    diagnostic_ok = bool(canary in err)
    assert diagnostic_ok, 'the local excerpt must reach the worker stderr'
    diagnostic_ok = bool(canary in records[-1]['last_error']['message'])
    assert diagnostic_ok, 'local presence preserves bounded excerpt'
    diagnostic_ok = bool(canary in exc.local)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    # Known-negatives: the release (note, reason_code) and the refusal's shown text never carry it.
    label = 'harness claude-code: exit 1, no JSON answer'
    diagnostic_ok = bool(exc.reason == label and canary not in str(exc))
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    fields = work.release_fields(exc)
    diagnostic_ok = bool(fields == {'note': 'the agent could not start: ' + label, 'reason_code': 'harness_error'})
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(canary not in repr(fields))
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(records[-1]['last_error']['reason_code'] == 'harness_error')
    assert diagnostic_ok, 'failure diagnostic contract must hold'


def test_apu_work_prints_local_excerpt_after_its_safe_label(monkeypatch, tmp_path, capsys):
    """`apu work` (cli.py) prints the refusal's safe label, then the same bounded excerpt, on stderr only."""
    from apu import cli
    canary = 'canary-' + secrets.token_hex(8)
    label = 'harness claude-code: exit 1, no JSON answer'
    exc = work.ExecutionRefused(label, 'harness_error', None, label + ': ' + canary + '\x1b[2J')

    def fail(*a):
        raise exc
    monkeypatch.setattr(work, 'work', fail)
    monkeypatch.setattr(cli, '_resolve_run_target', lambda *a: ({}, tmp_path, 0))
    monkeypatch.setattr(cli, 'validate', lambda data: [])
    monkeypatch.setattr(cli.signal, 'signal', lambda *a: None)
    rc = cli._main(['work', 'agent.yaml', '--queue', 'http://127.0.0.1:1/queues/q', '--token-file', 'owner'])
    out, err = capsys.readouterr()
    diagnostic_ok = bool(rc == 1)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    lines = err.splitlines()
    diagnostic_ok = bool(label in lines and canary in lines[lines.index(label) + 1])
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(canary not in out)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool('\x1b' not in err)
    assert diagnostic_ok, 'the excerpt is printed through local_message (no control bytes)'


def refusal(record):
    # Byte for byte what the child prints: json.dumps (ASCII escapes) and print's newline.
    return raw_refusal((json.dumps(record) + '\n').encode())


def raw_refusal(raw):
    return work._refusal(io.BytesIO(raw))


@pytest.mark.parametrize('local', ['x' * 500, 'harness claude-code: exit 1, no JSON answer: LOCAL-CANARY', None])
def test_child_local_excerpt_is_kept_off_the_release(local):
    record = {'error': 'harness claude-code: exit 1, no JSON answer', 'reason_code': 'harness_error',
              'retry_after': None}
    if local is not None:
        record['local'] = local
    exc = refusal(record)
    assert exc.local == local
    assert exc.reason == record['error']
    assert 'LOCAL-CANARY' not in repr(work.release_fields(exc))


@pytest.mark.parametrize('local', [7, ['LOCAL-CANARY'], {'m': 'LOCAL-CANARY'}, True, 'x' * 501])
def test_child_local_excerpt_must_be_a_bounded_str(local):
    with pytest.raises(work.WorkError, match='invalid failure record'):
        refusal({'error': 'x', 'reason_code': 'harness_error', 'retry_after': None, 'local': local})


# Round 2: the child's json.dumps escapes each non-ASCII
# character to \\uXXXX (6 bytes; 12 for one outside the BMP), so a full "local" overflowed the parent's 1200-byte read
# and a usage limit turned into a silent harness_error with no reset and no excerpt.
READ_BOUND = 12 * (work.MAX_REASON_CHARS + work.MAX_LOCAL_CHARS) + 256   # the ceo's ruled bound (23:4xZ)


@pytest.mark.parametrize('error,local', [
    ('usage limit reached', '\u2019' * 500),                       # the ruled case: 6 bytes per character
    ('usage limit reached', '\u2019' * 120 + 'x' * 380),            # the peer's probe, 1229 bytes
    ('\U0001F600' * 300, '\U0001F600' * 500),                       # the encoded worst case: 12 bytes per character
])
def test_limit_record_with_non_ascii_local_keeps_every_field(error, local):
    record = {'error': error, 'reason_code': 'limit', 'retry_after': '2026-12-15T09:00:00Z', 'local': local}
    raw = (json.dumps(record) + '\n').encode()
    assert 1200 < len(raw) <= READ_BOUND
    exc = raw_refusal(raw)
    assert (exc.reason, exc.reason_code, exc.retry_after, exc.local) == (
        error, 'limit', '2026-12-15T09:00:00Z', local)
    assert work.release_fields(exc)['reason_code'] == 'limit'


def test_error_only_record_with_300_non_ascii_keeps_its_code():
    """Peer NIT: "error" alone overflowed at the base (d2a8275e) with 300 non-ASCII characters."""
    error = '\u05e9' * work.MAX_REASON_CHARS
    exc = refusal({'error': error, 'reason_code': 'timeout', 'retry_after': None})
    assert (exc.reason, exc.reason_code, exc.local) == (error, 'timeout', None)


@pytest.mark.parametrize('raw', [
    # Valid JSON when read whole, but longer than the bound: the read cuts it.
    b'{"error": "x",' + b' ' * READ_BOUND + b'"reason_code": "limit", "retry_after": "2026-12-15T09:00:00Z"}\n',
    # The child stopped mid-record: no closing newline.
    b'{"error": "x", "reason_code": "li',
    b'{"error": "x", "reason_code": "limit", "retry_after": "2026-12-15T09:00:00Z"}',
])
def test_record_cut_at_the_read_bound_is_an_invalid_record(raw):
    """Never a silent harness_error: a cut or incomplete record is an invalid failure record."""
    with pytest.raises(work.WorkError, match='invalid failure record'):
        raw_refusal(raw)


SECRET = 'sk-ant-api03-' + 'Q7' * 30   # a 48+ URL-safe run: apuq redact covers it
TOKEN_BODY = 'Q7' * 30
SLICE = 16


def leaks_token(text):
    """CSO security-check NIT-2: `SECRET not in text` passes on a partial redaction (the body run left in after its
    prefix), so the body and every 16-character slice of it must be absent too."""
    text = text or ''
    return SECRET in text or TOKEN_BODY in text or any(
        TOKEN_BODY[i:i + SLICE] in text for i in range(len(TOKEN_BODY) - SLICE + 1))


def test_leak_check_catches_a_partial_redaction():
    """Known-negative for the check itself: a tail-only leak passes `SECRET not in` but must count as a leak."""
    tail_only = 'claude: sk-ant-[redacted] ' + TOKEN_BODY[-SLICE:]
    diagnostic_ok = bool(SECRET not in tail_only)
    assert diagnostic_ok, 'tail-only sample contains the whole secret'
    assert leaks_token(tail_only)
    assert leaks_token('x' + TOKEN_BODY + 'x')
    assert not leaks_token('claude: [redacted]')


def test_secret_in_claude_stderr_is_redacted_in_worker_stderr_and_presence(monkeypatch, tmp_path, capsys):
    """CSO security-check NIT-1: before 1389874b only safe_reason reached presence; the excerpt path is new."""
    exc = refused_by_real_child(tmp_path, monkeypatch, SECRET)
    capsys.readouterr()
    code, records = worker_main(monkeypatch, tmp_path, exc)
    err = capsys.readouterr().err
    message = records[-1]['last_error']['message']
    diagnostic_ok = bool(code == 1)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(not leaks_token(err) and not leaks_token(message) and not leaks_token(exc.local))
    assert diagnostic_ok, 'the secret shape must not reach worker stderr or presence'
    diagnostic_ok = bool('[redacted]' in err and '[redacted]' in message)
    assert diagnostic_ok, 'the redaction marker must replace it'


def test_secret_in_claude_stderr_is_redacted_in_apu_work_stderr(monkeypatch, tmp_path, capsys):
    from apu import cli
    exc = refused_by_real_child(tmp_path, monkeypatch, SECRET)
    capsys.readouterr()

    def fail(*a):
        raise exc
    monkeypatch.setattr(work, 'work', fail)
    monkeypatch.setattr(cli, '_resolve_run_target', lambda *a: ({}, tmp_path, 0))
    monkeypatch.setattr(cli, 'validate', lambda data: [])
    monkeypatch.setattr(cli.signal, 'signal', lambda *a: None)
    rc = cli._main(['work', 'agent.yaml', '--queue', 'http://127.0.0.1:1/queues/q', '--token-file', 'owner'])
    out, err = capsys.readouterr()
    diagnostic_ok = bool(rc == 1)
    assert diagnostic_ok, 'failure diagnostic contract must hold'
    diagnostic_ok = bool(not leaks_token(err) and not leaks_token(out))
    assert diagnostic_ok, 'the secret shape must not reach apu work stdout or stderr'
    diagnostic_ok = bool('[redacted]' in err)
    assert diagnostic_ok, 'the redaction marker must replace it'
