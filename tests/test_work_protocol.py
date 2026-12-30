"""G101 T2b G05: `apu work` reads the queue's protocol before any claim (HLD §8 "Loop changes"; units/T2b.acceptance.md).

`legacy_goals` comes from `queue.protocol == 'goals'`; `--legacy-goals` keeps working. Without that flag a missing
protocol, or one not in `work.SUPPORTED_PROTOCOLS = ('goals', 'conversation')`, is exit 2 naming it, and no claim is
sent. D1 refuses `x-new` on create, so only a fixture can serve it: a local HTTP server that records every request.

Red on apu main 2a74d8b4: work() never reads the queue, it claims at once (`POST /queues/Q/claim`) whatever the
protocol, and there is no SUPPORTED_PROTOCOLS."""

from __future__ import annotations

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from apu import cli, work
from tests.test_run import bare_repo

ABSENT = object()


class Fixture:
    """A queue server for one queue ``Q``: ``GET /queues/Q`` answers ``protocol`` (or no such field), a claim gets
    ``claimed`` (a goal, or None), anything else gets ``{}``. ``requests`` holds every (method, path)."""

    def __init__(self, protocol, claimed=None, read=None):
        # read: None answers GET /queues/Q; ('403', detail) refuses it with that detail; ('hang', seconds) holds it
        self.protocol, self.claimed, self.requests, self.read, self.bearers = protocol, claimed, [], read, []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _answer(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read(self):
                length = int(self.headers.get('Content-Length') or 0)
                if length:
                    self.rfile.read(length)

            def do_GET(self):
                fixture.requests.append(('GET', self.path))
                fixture.bearers.append(self.headers.get('Authorization'))
                if self.path == '/queues/Q' and fixture.read and fixture.read[0] == '403':
                    data = json.dumps({'detail': fixture.read[1]}).encode()
                    self.send_response(403)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif self.path == '/queues/Q' and fixture.read and fixture.read[0] == 'hang':
                    time.sleep(fixture.read[1])
                elif self.path == '/queues/Q':
                    body = {'name': 'Q', 'owner': 'owner', 'domain': '', 'apu_type': None, 'wip': 3,
                            'my_rights': ['view', 'run']}
                    if fixture.protocol is not ABSENT:
                        body['protocol'] = fixture.protocol
                    self._answer(body)
                else:
                    self._answer({})

            def do_POST(self):
                fixture.requests.append(('POST', self.path))
                self._read()
                if self.path == '/queues/Q/claim':
                    self._answer({'goal': fixture.claimed})
                else:
                    self._answer({})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/queues/Q'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()

    def claims(self) -> int:
        return sum(1 for method, path in self.requests if method == 'POST' and path.endswith('/claim'))


@pytest.fixture
def agent(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv('APU_CACHE', str(tmp_path / 'cache'))
    path = tmp_path / 'agent.yaml'
    path.write_text(yaml.safe_dump({'name': 't-agent', 'model': {'provider': 'anthropic', 'id': 'm'},
                                    'repos': [{'url': bare_repo(tmp_path, 'demo', {'f.txt': 'f'})}]}))
    saved = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM)}
    yield path
    for number, handler in saved.items():
        signal.signal(number, handler)


def run_work(agent: Path, tmp_path: Path, url: str, *extra: str, token_value: str = 't') -> int:
    token = tmp_path / 'token'
    token.write_text(token_value)
    return cli.main(['work', str(agent), '--queue', url, '--token-file', str(token), '--max-tasks', '1',
                     '--idle-timeout', '0.2', '--poll-interval', '0.05', *extra])


def test_supported_protocols_constant():
    constant = getattr(work, 'SUPPORTED_PROTOCOLS', None) == ('goals', 'conversation')
    assert constant, "apu.work.SUPPORTED_PROTOCOLS is not ('goals', 'conversation')"


def test_unknown_protocol_exit_2_no_claim(agent, tmp_path, capsys):
    with Fixture('x-new') as fixture:
        code = run_work(agent, tmp_path, fixture.url)
        err = capsys.readouterr().err
        refused = code == 2 and 'x-new' in err
        assert refused, 'apu work on a queue with protocol x-new did not exit 2 naming x-new'
        asked = ('GET', '/queues/Q') in fixture.requests
        assert asked, 'apu work did not read GET /queues/Q'
        unclaimed = fixture.claims() == 0
        assert unclaimed, 'apu work sent a claim to a queue whose protocol it does not support'
    # known-negative of the refusal itself: --legacy-goals keeps the old path, which claims
    with Fixture('x-new') as legacy:
        code = run_work(agent, tmp_path, legacy.url, '--legacy-goals')
        old_path = code == 0 and legacy.claims() >= 1
        assert old_path, 'apu work --legacy-goals no longer runs the old claim loop'


def test_missing_protocol_exit_2_no_claim(agent, tmp_path, capsys):
    with Fixture(ABSENT) as fixture:
        code = run_work(agent, tmp_path, fixture.url)
        err = capsys.readouterr().err
        refused = code == 2 and 'protocol' in err
        assert refused, 'apu work on a queue with no protocol field did not exit 2 naming the protocol'
        unclaimed = fixture.claims() == 0
        assert unclaimed, 'apu work sent a claim to a queue that named no protocol'


def test_mixed_protocol_exit_2_no_claim(agent, tmp_path, capsys):
    """`mixed` is a migrated queue's derived protocol; SUPPORTED_PROTOCOLS never holds it (HLD §8)."""
    with Fixture('mixed') as fixture:
        code = run_work(agent, tmp_path, fixture.url)
        err = capsys.readouterr().err
        refused = code == 2 and 'mixed' in err and fixture.claims() == 0
        assert refused, 'apu work on a mixed queue did not exit 2 naming mixed before any claim'


@pytest.mark.parametrize('protocol', ['goals', 'conversation'])
def test_supported_protocol_reaches_the_claim(agent, tmp_path, protocol):
    """The control for the refusals above: a supported protocol is read and then claimed, as today."""
    with Fixture(protocol) as fixture:
        code = run_work(agent, tmp_path, fixture.url)
        ran = code == 0 and fixture.claims() >= 1
        assert ran, 'apu work on a supported protocol did not reach the claim loop and idle out with 0'
        read_first = fixture.requests[0] == ('GET', '/queues/Q')
        assert read_first, 'apu work did not read the queue protocol before its first claim'


CANARY = 'apuq-canary-7f3e9b1c5d2a'


@pytest.mark.parametrize('protocol', ['goals', 'mixed'])
def test_stored_worker_credential_protocol_read(protocol):
    """A stored Secret authenticates without a token file; mixed still refuses before claims."""
    from apuq.cli.secrets import Secret
    with Fixture(protocol) as fixture:
        client = work.QueueClient(fixture.url, token=Secret(CANARY))
        if protocol == 'goals':
            assert work.queue_protocol(client) == 'goals'
        else:
            with pytest.raises(work.ProtocolRefused):
                work.queue_protocol(client)
        authenticated = fixture.bearers == ['Bearer ' + CANARY]
        assert authenticated, 'stored credential must reach the protocol endpoint'
        assert fixture.claims() == 0
        safe = CANARY not in repr(vars(client))
        assert safe, 'stored credential must remain opaque in client diagnostics'


def _read_failed_closed(fixture, code, err, what):
    """A failed protocol read stops the worker: non-zero exit, no claim, no token in stderr (CSO NIT-1 on d0ab17dd).

    The fail-open mutant (a failed read falls through to the claim loop) claims and idles out with 0 here."""
    sent = fixture.bearers[:1] == ['Bearer ' + CANARY]
    assert sent, f'{what}: the fixture did not see the canary token, so "no token in stderr" would prove nothing'
    unclaimed = fixture.claims() == 0
    assert unclaimed, f'apu work sent a claim after {what} on the protocol read (fail-open)'
    stopped = code == 1
    assert stopped, f'apu work exited {code} after {what} on the protocol read, not 1'
    leaked = CANARY in err
    assert not leaked, f'apu work printed the token to stderr after {what}'
    said = 'protocol read failed' in err and 'nothing was claimed' in err
    assert said, f'apu work stderr after {what} does not say the protocol read failed and nothing was claimed'


def test_protocol_read_403_exit_1_no_claim(agent, tmp_path, capsys):
    with Fixture('conversation', read=('403', 'no view right for ' + CANARY)) as fixture:
        code = run_work(agent, tmp_path, fixture.url, token_value=CANARY)
        err = capsys.readouterr().err
        _read_failed_closed(fixture, code, err, 'a 403')
        shown = 'queue HTTP 403' in err and '[redacted]' in err
        assert shown, 'apu work stderr after a 403 lost the status or the redaction mark'


def test_protocol_read_timeout_exit_1_no_claim(agent, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(work, 'QUEUE_REQUEST_SECONDS', 0.5)
    monkeypatch.setattr(work, 'QUEUE_CONNECT_SECONDS', 0.5)
    with Fixture('conversation', read=('hang', 3)) as fixture:
        code = run_work(agent, tmp_path, fixture.url, token_value=CANARY)
        err = capsys.readouterr().err
        _read_failed_closed(fixture, code, err, 'a timeout')


def test_protocol_read_failures_control(agent, tmp_path):
    """Known-negative for the two tests above: the same canary token on a readable queue reaches the claim."""
    with Fixture('conversation') as fixture:
        code = run_work(agent, tmp_path, fixture.url, token_value=CANARY)
        ran = code == 0 and fixture.claims() >= 1 and fixture.bearers[:1] == ['Bearer ' + CANARY]
        assert ran, 'with the canary token a readable conversation queue did not reach the claim loop'


GOAL = {'ref': 'Q:1', 'worker': 'w', 'goal': 'g', 'state': 'in_progress', 'acceptance': [],
        'lease_expires': 4102444800.0}


class LegacyReached(Exception):
    pass


@pytest.mark.parametrize('protocol, legacy', [('goals', True), ('conversation', False)])
def test_goals_protocol_selects_legacy_path(agent, tmp_path, monkeypatch, capsys, protocol, legacy):
    """`legacy_goals` from `queue.protocol == 'goals'`, with no flag: a `goals` queue's claimed goal goes to the
    basic path (execute); a `conversation` queue's goal goes to the rolling path, which refuses a goal with no
    claim_generation before any execution (the known-negative)."""
    calls = []

    def fake_execute(*_a, **_kw):
        calls.append(1)
        raise LegacyReached()

    monkeypatch.setattr(work, 'execute', fake_execute)
    with Fixture(protocol, claimed=dict(GOAL)) as fixture:
        try:
            run_work(agent, tmp_path, fixture.url)
        except LegacyReached:
            pass
        err = capsys.readouterr().err
        path_ok = (calls == [1]) if legacy else (calls == [] and 'rolling execution requires conversation claim' in err)
        assert path_ok, 'the queue protocol did not select the basic path for goals and the rolling path otherwise'
        released = any(method == 'POST' and path == '/goals/Q%3A1/transition' for method, path in fixture.requests)
        assert released, 'the claimed goal was not released after the stop'
