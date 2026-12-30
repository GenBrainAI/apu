"""J18: a worker that waits for another worker's lease prints a progress line at least every 60 s.

A fake clock and a fake queue client: no network, no process, no sleep.
"""
import io
import json
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest

import apu.work as worker
from apu.work import QueueError

TOKEN = 'canary-token-5c1f'
QUEUE = 'canary-queue-9d2e'
GOAL_TEXT = 'canary-goal-text-71ab'
REF = QUEUE + ':canary-ref-44'


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def time(self):
        return 1_000_000.0 + self.t

    def sleep(self, seconds):
        self.t += seconds


class Queue:
    """Claims return no goal until claim_at; then one goal. Goal-list reads follow `listing`."""

    def __init__(self, clock, claim_at, listing):
        self.clock = clock
        self.claim_at = claim_at
        self.listing = listing
        self.queue_path = '/queues/' + QUEUE
        self._token = TOKEN
        self.reads = 0

    def request(self, method, path, data=None, **limits):
        if method == 'POST' and path == self.queue_path + '/claim':
            if self.claim_at is not None and self.clock.t >= self.claim_at:
                self.claim_at = None
                return {'goal': {'ref': REF, 'worker': 'w/2', 'goal': GOAL_TEXT,
                                 'lease_expires': self.clock.time() + 600}}
            return {'goal': None}
        if method == 'GET' and path == self.queue_path + '/goals?state=in_progress':
            self.reads += 1
            return self.listing(self.clock)
        raise AssertionError('unexpected request')


def leased(clock):
    # Another worker holds one goal whose lease ends at t = 600 s.
    return {'queue': QUEUE, 'goals': [{'ref': REF, 'goal': GOAL_TEXT, 'worker': 'w/1', 'state': 'in_progress',
                                       'lease_expires': 1_000_600.0}]}


def refused(clock):
    raise QueueError('queue HTTP 403: missing grant: view; ' + TOKEN, status=403)


def broken(clock):
    raise QueueError('queue transport failed; request outcome may be unknown', ambiguous=True)


def malformed(clock):
    return {'goals': [{'lease_expires': 'soon'}, 'x', {'lease_expires': True}]}


def run(monkeypatch, claim_at, listing, idle_timeout=900):
    clock = Clock()
    queue = Queue(clock, claim_at, listing)
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=clock.monotonic, time=clock.time,
                                                        sleep=clock.sleep))
    monkeypatch.setattr(worker, 'QueueClient', lambda *a: queue)
    monkeypatch.setattr(worker, 'execute', lambda *a: {'answer': 'done', 'seconds': 1.0})

    def transition(ref, action, **fields):
        return {'state': 'testing', 'evidence': fields.get('evidence')}
    queue.transition = transition
    options = SimpleNamespace(poll_interval=.2, heartbeat_interval=30, task_timeout=300,
                              idle_timeout=idle_timeout, max_tasks=1, legacy_goals=True,
                              queue='http://127.0.0.1:1/queues/' + QUEUE, token_file='unused', harness=None)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = worker.work({}, None, options)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    return rc, lines, queue, out.getvalue()


def waiting(lines):
    return [e for e in lines if e['event'] == 'waiting']


def test_a_worker_waiting_for_a_lease_prints_waiting_every_60_s(monkeypatch):
    rc, lines, _, _ = run(monkeypatch, 610, leased)
    events = waiting(lines)
    ok = bool([e['waited_seconds'] for e in events] == [60 * k for k in range(1, 11)])
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:waiting-every-60'
    ok = bool(rc is None or rc == 0) and bool([e['event'] for e in lines][-2:] == ['claimed', 'submitted'])
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:then-claims'
    ok = bool(all(e['processed'] == 0 and e['idle_timeout'] == 900 for e in events))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:fields'


def test_waiting_names_the_leased_count_and_when_the_next_lease_ends(monkeypatch):
    _, lines, queue, _ = run(monkeypatch, 610, leased)
    first = waiting(lines)[0]
    ok = bool(first.get('in_progress') == 1 and first.get('next_lease_ends_in') == 540)
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:lease-fields'
    ok = bool(queue.reads == 10)  # one read per waiting line, never per poll
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:one-read-per-line'


def test_a_refused_read_still_prints_and_is_never_retried(monkeypatch):
    _, lines, queue, _ = run(monkeypatch, 610, refused)
    events = waiting(lines)
    ok = bool(len(events) == 10 and all('in_progress' not in e and 'next_lease_ends_in' not in e for e in events))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:refused-still-prints'
    ok = bool(queue.reads == 1)  # no read rights: skipped for the rest of the run
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:refused-no-retry'


@pytest.mark.parametrize('listing', [broken, malformed])
def test_a_failed_or_odd_read_never_raises_into_the_loop(monkeypatch, listing):
    _, lines, queue, _ = run(monkeypatch, 610, listing)
    events = waiting(lines)
    ok = bool(len(events) == 10 and all('next_lease_ends_in' not in e for e in events))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:failed-read'
    ok = bool(queue.reads == 10)  # retried at most once per waiting line
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:failed-read-rate'


def test_kn_a_worker_that_claims_within_60_s_prints_no_waiting_line(monkeypatch):
    _, lines, queue, _ = run(monkeypatch, 59, leased)
    ok = bool(waiting(lines) == [] and queue.reads == 0)
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:kn-short-wait'


def test_kn_the_idle_timeout_still_ends_the_worker(monkeypatch):
    rc, lines, _, _ = run(monkeypatch, None, leased, idle_timeout=130)
    ok = bool(rc == 0 and [e['event'] for e in lines] == ['waiting', 'waiting', 'idle'])
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:kn-idle'


@pytest.mark.parametrize('listing', [leased, refused, broken])
def test_kn_no_waiting_line_carries_the_token_queue_ref_or_goal_text(monkeypatch, listing):
    _, lines, _, raw = run(monkeypatch, 610, listing)
    printed = json.dumps(waiting(lines))
    ok = bool(waiting(lines)) and not any(c in printed for c in (TOKEN, QUEUE, REF, GOAL_TEXT, '127.0.0.1'))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:kn-canaries'
    ok = bool(all(set(e) <= {'event', 'processed', 'waited_seconds', 'idle_timeout', 'in_progress',
                             'next_lease_ends_in'} for e in waiting(lines)))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:kn-fields'


# CSO on #117: a lease value the queue sends is untrusted input; the waiting read has one overall time limit.

def huge(clock):
    return {'goals': [{'lease_expires': 10 ** 4000}, {'lease_expires': -(10 ** 4000)}]}


def far(clock):
    return {'goals': [{'lease_expires': 1e300}, {'lease_expires': clock.time() + 10 ** 9}]}


@pytest.mark.parametrize('listing', [huge, far])
def test_an_absurd_lease_value_prints_no_lease_seconds_and_never_raises(monkeypatch, listing):
    rc, lines, queue, _ = run(monkeypatch, 610, listing)
    events = waiting(lines)
    ok = bool(len(events) == 10 and all('next_lease_ends_in' not in e for e in events))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:absurd-lease'
    ok = bool(all(e.get('in_progress') == 2 for e in events))
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:absurd-lease-count'
    ok = bool([e['event'] for e in lines][-2:] == ['claimed', 'submitted'])
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:absurd-lease-claims'


class Drip:
    """A goal-list reply that arrives one byte per `read1`, each costing `cost` seconds of the fake clock
    (a slow or hostile server: every socket read returns before the 10 s socket timeout)."""

    def __init__(self, clock, body, cost):
        self.clock, self.body, self.cost, self.at = clock, body, cost, 0

    def read1(self, n=-1):
        if self.at >= len(self.body):
            return b''
        self.clock.t += self.cost
        self.at += 1
        return self.body[self.at - 1:self.at]

    def read(self, n=-1):
        out = b''
        while n < 0 or len(out) < n:
            chunk = self.read1()
            if not chunk:
                break
            out += chunk
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class DripOpener:
    def __init__(self, clock, body, cost):
        self.clock, self.body, self.cost, self.timeouts = clock, body, cost, []

    def open(self, req, timeout=None):
        self.timeouts.append(timeout)
        return Drip(self.clock, self.body, self.cost)


@pytest.mark.parametrize('cost', [4.0, 0.01])
def test_the_waiting_read_has_one_overall_time_limit(monkeypatch, tmp_path, cost):
    """A drip of 4 s per byte keeps every socket read under its timeout; the read still ends within a bound, so
    the gap between two claims stays bounded. Control (0.01 s per byte): the same reply is read whole."""
    clock = Clock()
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=clock.monotonic, time=clock.time,
                                                        sleep=clock.sleep))
    token = tmp_path / 'token'
    token.write_text(TOKEN)
    client = worker.QueueClient('http://127.0.0.1:1/queues/' + QUEUE, str(token))
    body = json.dumps({'goals': [{'lease_expires': 1_000_600.0}]}).encode()
    client.opener = DripOpener(clock, body, cost)
    fields, readable = worker._waiting_fields(client)
    ok = bool(readable)
    assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:drip-readable'
    if cost > 1:
        ok = bool(fields == {} and clock.t <= 20)
        assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:drip-bounded'
        ok = bool(all(t is not None and t <= 10 for t in client.opener.timeouts))
        assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:drip-socket-timeout'
    else:
        ok = bool(fields == {'in_progress': 1, 'next_lease_ends_in': 600} and clock.t < 5)
        assert ok, 'diagnostic check failed: tests/test_fix_work_waiting.py:drip-control'
