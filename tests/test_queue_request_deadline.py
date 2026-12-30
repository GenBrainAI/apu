"""Every APU queue request has one overall deadline, headers included (secrev spec, board 163549c4).

Real sockets on 127.0.0.1, no model. The deadline is patched to 1 s and a hostile server drips 0.3 s per
byte, so every single read returns well under the 10 s socket timeout. Each request runs in a thread joined
with ``deadline + 0.5`` s: a thread still alive then is the failure, so a red run costs seconds, not minutes.
"""
import ast
import io
import json
from pathlib import Path
import socket
import ssl
import subprocess
import threading
import time

import pytest

import apu.work as worker
from apu.work import QueueClient, QueueError, WorkError

DEADLINE = 1.0
DRIP = 0.3
SLACK = 0.5
WORK_PY = Path(worker.__file__)


class Server:
    """One fake queue on 127.0.0.1 that answers every connection the way ``mode`` says."""

    def __init__(self, mode, tls=None):
        self.mode, self.tls = mode, tls
        self.stop = threading.Event()
        self.paths = []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.threads = [threading.Thread(target=self._accept, daemon=True)]
        self.threads[0].start()

    def _accept(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def _drip(self, conn, data):
        for i in range(len(data)):
            if self.stop.is_set():
                return
            conn.sendall(data[i:i + 1])
            self.stop.wait(DRIP)

    def _serve(self, conn):
        try:
            if self.tls is not None:
                conn = self.tls.wrap_socket(conn, server_side=True)
            head = b''
            while b'\r\n\r\n' not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            top, rest = head.split(b'\r\n\r\n', 1)
            length = 0
            for line in top.split(b'\r\n')[1:]:
                name, _, value = line.partition(b':')
                if name.strip().lower() == b'content-length':
                    length = int(value)
            while len(rest) < length:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                rest += chunk
            self.paths.append(top.split(b'\r\n')[0].split(b' ')[1].decode())
            reply = json.dumps({'ok': True}).encode()
            headers = (b'HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n'
                       b'Connection: close\r\n\r\n')
            if self.mode == 'control':
                conn.sendall(headers % (b'200 OK', len(reply)) + reply)
            elif self.mode == 'header':
                self._drip(conn, headers % (b'200 OK', len(reply)) + reply)
            elif self.mode == 'body':
                conn.sendall(headers % (b'200 OK', len(reply)))
                self._drip(conn, reply)
            elif self.mode == 'error-body':
                refusal = json.dumps({'error': 'Internal', 'detail': 'x' * 40}).encode()
                conn.sendall(headers % (b'500 Internal Server Error', len(refusal)))
                self._drip(conn, refusal)
            elif self.mode == 'silence':
                self.stop.wait(60)
            elif self.mode == 'bad-status':      # not an HTTP status line: http.client's BadStatusLine
                conn.sendall(b'HELLO\r\n\r\n')
            elif self.mode == 'short-body':      # 10 of 100 promised bytes, then close: IncompleteRead
                conn.sendall(headers % (b'200 OK', 100) + reply[:10])
            elif self.mode == 'long-header':     # one header line over http.client's 65 536 bytes: LineTooLong
                conn.sendall(b'HTTP/1.1 200 OK\r\nX-Long: ' + b'a' * 70000 + b'\r\n\r\n')
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.listener.close()
        for thread in self.threads:
            thread.join(3)


def client_for(tmp_path, port, scheme='http'):
    credential = tmp_path / 'credential'
    credential.write_text('test-credential-value')
    return QueueClient(f'{scheme}://127.0.0.1:{port}/queues/Q', str(credential))


def in_thread(call):
    """Run ``call`` in a daemon thread; return (thread, outcome dict filled when it ends)."""
    outcome = {}

    def go():
        started = time.monotonic()
        try:
            outcome['value'] = call()
        except BaseException as exc:   # noqa: B036 - the test reads the type, never the text
            outcome['raised'] = exc
        outcome['seconds'] = time.monotonic() - started

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread, outcome


@pytest.fixture
def short_deadline(monkeypatch):
    monkeypatch.setattr(worker, 'QUEUE_REQUEST_SECONDS', DEADLINE, raising=False)


@pytest.mark.parametrize('mode', ['control', 'header', 'body', 'error-body', 'silence'])
def test_a_queue_request_ends_by_its_deadline(tmp_path, short_deadline, mode):
    server = Server(mode)
    try:
        client = client_for(tmp_path, server.port)
        thread, outcome = in_thread(lambda: client.request('POST', '/queues/Q/claim', {}))
        thread.join(DEADLINE + SLACK)
        ok = bool(not thread.is_alive())
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:ended-by-deadline'
        if mode == 'control':
            ok = bool(outcome.get('value') == {'ok': True} and outcome['seconds'] < 0.5)
            assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:control-fast'
        else:
            ok = bool(isinstance(outcome.get('raised'), QueueError) and outcome['raised'].ambiguous)
            assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:ambiguous-queue-error'
        ok = bool(server.paths == ['/queues/Q/claim'])
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:request-reached-server'
    finally:
        server.close()
        thread.join(3)


@pytest.fixture
def tls_pair(tmp_path, monkeypatch):
    """A self-signed certificate for 127.0.0.1; the client trusts exactly it, with hostname checking on."""
    key, cert = tmp_path / 'key.pem', tmp_path / 'cert.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-nodes', '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=127.0.0.1',
                    '-addext', 'subjectAltName=IP:127.0.0.1'], check=True, capture_output=True, timeout=30)
    server_side = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_side.load_cert_chain(str(cert), str(key))
    monkeypatch.setattr(ssl, '_create_default_https_context',
                        lambda *a, **k: ssl.create_default_context(cafile=str(cert)))
    return server_side


@pytest.mark.parametrize('mode', ['control', 'header'])
def test_a_tls_queue_request_ends_by_its_deadline(tmp_path, short_deadline, tls_pair, mode):
    """The deadline reaches the ssl socket: a header drip over TLS ends too. Control: TLS answers fast."""
    server = Server(mode, tls=tls_pair)
    try:
        client = client_for(tmp_path, server.port, scheme='https')
        thread, outcome = in_thread(lambda: client.request('POST', '/queues/Q/claim', {}))
        thread.join(DEADLINE + SLACK)
        ok = bool(not thread.is_alive())
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:tls-ended-by-deadline'
        if mode == 'control':
            ok = bool(outcome.get('value') == {'ok': True} and outcome['seconds'] < 0.5)
            assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:tls-control-fast'
        else:
            ok = bool(isinstance(outcome.get('raised'), QueueError) and outcome['raised'].ambiguous)
            assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:tls-ambiguous'
    finally:
        server.close()
        thread.join(3)


def test_a_stalled_heartbeat_stops_the_child_before_the_lease_ends(tmp_path, short_deadline, monkeypatch):
    """Q3: a heartbeat that never answers must not freeze the poll loop past the lease, or another worker
    can claim the goal while this child still runs (a duplicate execution)."""
    server = Server('silence')
    stopped = []

    class Proc:
        pid = 41001
        returncode = None

        def __init__(self, *args, **kwargs):
            self.stdin = io.BytesIO()

        def poll(self):
            return None

    monkeypatch.setattr(worker, '_require_child_ownership', lambda: None)
    monkeypatch.setattr(worker, '_completion', lambda fd: None)    # the child keeps running
    monkeypatch.setattr(worker, 'stop_child', lambda proc: stopped.append(time.time()))
    monkeypatch.setattr(worker.subprocess, 'Popen', Proc)
    lease = time.time() + 3
    goal = dict(ref='Q:task', worker='core-1', conversation='Q:thread', claim_generation=3, lease_expires=lease)
    try:
        client = client_for(tmp_path, server.port)
        thread, outcome = in_thread(lambda: worker.execute({}, Path('.'), 'test', 'prompt', client, goal, 0.1, 60))
        thread.join(max(0.1, lease - time.time()) + SLACK)
        ok = bool(not thread.is_alive())
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:lease-loop-ended'
        ok = bool(isinstance(outcome.get('raised'), WorkError))
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:lease-named-error'
        ok = bool(len(stopped) == 1 and stopped[0] < lease)
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:child-stopped-before-lease'
        ok = bool(server.paths == ['/goals/Q%3Atask/transition'])
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:heartbeat-was-sent'
    finally:
        server.close()
        thread.join(3)


# The carrier guard: Q1-Q9 share the fix only if no queue byte can travel any other way.

HTTP_OPENERS = {'urlopen', 'HTTPConnection', 'HTTPSConnection', 'create_connection', 'build_opener'}
DEADLINE_HANDLERS = {'_DeadlineHTTPHandler', '_DeadlineHTTPSHandler'}


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def carrier_violations(source):
    """Places where work.py could open HTTP outside the deadline carrier, as (function, what)."""
    found = []
    request_sets_deadline = False

    def visit(node, scope):
        nonlocal request_sets_deadline
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = scope + (child.name,)
            if isinstance(child, ast.Call):
                called = _name(child.func)
                where = '.'.join(scope)
                if (called == 'open' and isinstance(child.func, ast.Attribute)
                        and _name(child.func.value) == 'opener' and where != 'QueueClient.request'):
                    found.append((where, 'opener.open'))
                elif called == 'build_opener':
                    handlers = {_name(a.func) if isinstance(a, ast.Call) else _name(a) for a in child.args}
                    if where != 'QueueClient.__init__' or not DEADLINE_HANDLERS <= handlers:
                        found.append((where, 'build_opener'))
                elif called == 'create_connection' and not (scope and scope[0].startswith('_Deadline')):
                    found.append((where, called))
                elif called in HTTP_OPENERS - {'build_opener', 'create_connection'}:
                    found.append((where, called))
            if (isinstance(child, ast.Assign) and scope == ('QueueClient', 'request')
                    and any(isinstance(t, ast.Attribute) and t.attr == 'apu_deadline' for t in child.targets)):
                request_sets_deadline = True
            visit(child, inner)

    visit(ast.parse(source), ())
    if not request_sets_deadline:
        found.append(('QueueClient.request', 'no apu_deadline on the request'))
    return found


def test_every_queue_request_goes_through_the_deadline_carrier():
    ok = bool(carrier_violations(WORK_PY.read_text()) == [])
    assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:carrier'


@pytest.mark.parametrize('planted', [
    'def heartbeat(req):\n    return urllib.request.urlopen(req, timeout=10)\n',
    'def side(client, req):\n    return client.opener.open(req)\n',
    'class QueueClient:\n    def __init__(self):\n        self.opener = build_opener(NoRedirect())\n',
    'def raw():\n    return http.client.HTTPSConnection("h")\n',
])
def test_the_carrier_guard_catches_a_bypass(planted):
    """Known-negative for the guard: each planted bypass, appended to the real work.py, is reported."""
    ok = bool(len(carrier_violations(WORK_PY.read_text() + '\n\n' + planted))
              > len(carrier_violations(WORK_PY.read_text())))
    assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:guard-known-negative'


# NIT sweep item 4 (secrev spec ea788f25): an http.client.HTTPException is not an OSError, so it escaped request().

@pytest.mark.parametrize('mode', ['bad-status', 'short-body', 'long-header'])
def test_a_malformed_http_reply_is_the_ambiguous_queue_error(tmp_path, short_deadline, mode):
    server = Server(mode)
    try:
        client = client_for(tmp_path, server.port)
        thread, outcome = in_thread(lambda: client.request('POST', '/queues/Q/claim', {}))
        thread.join(DEADLINE + SLACK)
        ok = bool(not thread.is_alive())
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:malformed-ended'
        ok = bool(isinstance(outcome.get('raised'), QueueError) and outcome['raised'].ambiguous)
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:malformed-ambiguous'
    finally:
        server.close()
        thread.join(3)


@pytest.mark.parametrize('mode', ['short-body', 'bad-status'])
def test_a_broken_commit_reply_goes_through_the_read_back(tmp_path, short_deadline, mode):
    """A commit whose reply breaks off or is not HTTP is ambiguous: APU reads the commit back by commit_id, never
    crashes raw. (On py3.11 a short body already reads short and fails as JSON; bad-status was the escape.)"""
    server = Server(mode)
    goal = {'ref': 'Q:task', 'conversation': 'Q:thread', 'worker': 'w/1'}
    body = {'commit_id': 'c1', 'expected_revision': 0, 'claim_generation': 1, 'response': 'r', 'followups': []}
    try:
        client = client_for(tmp_path, server.port)
        thread, outcome = in_thread(lambda: worker.commit_result(client, goal, body))
        thread.join(2 * (DEADLINE + SLACK))
        ok = bool(not thread.is_alive())
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:commit-ended'
        ok = bool(isinstance(outcome.get('raised'), WorkError))
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:commit-named-error'
        ok = bool(server.paths == ['/goals/Q%3Atask/commit', '/goals/Q%3Atask/commits/c1'])
        assert ok, 'diagnostic check failed: tests/test_queue_request_deadline.py:commit-read-back'
    finally:
        server.close()
        thread.join(3)
