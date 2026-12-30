"""A gs:// bucket fetch has one overall deadline, headers and body included (task-3d6acbfd; secrev spec 163549c4).

sources.py's urlopen had only a per-recv timeout of 60 s, so a server dripping one byte at a time held a fetch far
longer. Real sockets on 127.0.0.1, no model: the deadline is patched to 1 s and the server drips 0.3 s per byte.
Each fetch runs in a thread joined with ``deadline + 0.5`` s; a thread still alive then is the failure.
"""
import json
import socket
import threading
import time

import pytest

import apu.sources as sources
from apu.sources import GcsSource, SourceError

DEADLINE = 1.0
DRIP = 0.3
SLACK = 0.5
BODY = b'0123456789abcdefghij'


class Server:
    """A fake GCS endpoint: metadata and media answered at once, or dripped, as ``mode`` says."""

    def __init__(self, mode, size=None):
        self.mode, self.size, self.media = mode, size, 0
        self.stop = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _drip(self, conn, data):
        for i in range(len(data)):
            if self.stop.is_set():
                return
            conn.sendall(data[i:i + 1])
            self.stop.wait(DRIP)

    def _serve(self, conn):
        try:
            head = b''
            while b'\r\n\r\n' not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            media = b'alt=media' in head.split(b'\r\n', 1)[0]
            self.media += media
            if media:
                reply, kind = BODY, b'application/octet-stream'
            else:
                reply, kind = json.dumps({'name': 'obj', 'generation': '1', 'size': self.size or str(len(BODY))}).encode(), b'application/json'
            headers = (b'HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n'
                       % (kind, len(reply)))
            if self.mode == 'control':
                conn.sendall(headers + reply)
            elif self.mode == 'header':          # the metadata request's status line and headers drip
                self._drip(conn, headers + reply) if not media else conn.sendall(headers + reply)
            elif self.mode == 'meta-body':       # the metadata JSON drips after prompt headers
                conn.sendall(headers)
                self._drip(conn, reply) if not media else conn.sendall(reply)
            elif self.mode == 'media-body':      # metadata is prompt; the object's bytes drip
                conn.sendall(headers)
                self._drip(conn, reply) if media else conn.sendall(reply)
            elif self.mode == 'silence':         # accept, then never write
                self.stop.wait(60)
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


def fetch():
    item, = list(GcsSource('gs://bucket/obj').items())
    with item.open() as stream:
        return stream.read()


def in_thread(call):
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
def gcs(monkeypatch):
    def start(mode, size=None):
        server = Server(mode, size)
        servers.append(server)
        monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{server.port}')
        return server
    servers = []
    monkeypatch.setattr(sources, 'ambient_token', lambda: (None, 'anonymous'))
    monkeypatch.setattr(sources, 'SOURCE_REQUEST_SECONDS', DEADLINE, raising=False)
    monkeypatch.setattr(sources, 'SOURCE_MIN_BYTES_PER_SECOND', 10 ** 9, raising=False)
    yield start
    for server in servers:
        server.close()


def test_control_fetch_is_fast(gcs):
    gcs('control')
    thread, outcome = in_thread(fetch)
    thread.join(DEADLINE + SLACK)
    assert not thread.is_alive(), 'a prompt server was not fetched in time'
    assert outcome.get('value') == BODY
    assert outcome['seconds'] < 0.5


@pytest.mark.parametrize('mode', ['header', 'meta-body', 'media-body', 'silence'])
def test_dripping_or_silent_bucket_ends_by_the_deadline(gcs, mode):
    gcs(mode)
    thread, outcome = in_thread(fetch)
    thread.join(DEADLINE + SLACK)
    assert not thread.is_alive(), 'the fetch outlived its deadline'
    assert isinstance(outcome.get('raised'), SourceError), 'a fetch past its deadline must end as a SourceError'


def test_media_deadline_grows_with_object_size(monkeypatch):
    """A large object is not cut off by the metadata deadline: its download allows a minimum rate."""
    monkeypatch.setattr(sources, 'SOURCE_REQUEST_SECONDS', 60)
    monkeypatch.setattr(sources, 'SOURCE_MIN_BYTES_PER_SECOND', 1024 * 1024)
    assert sources.download_seconds('104857600') == 60 + 100
    assert sources.download_seconds(None) == 60
    assert sources.download_seconds('not-a-size') == 60
    assert sources.download_seconds('-5') == 60


# NIT sweep item 2 (secrev spec ea788f25): GCS metadata decides the download deadline, so a size no object can have
# is refused before any download, never an OverflowError or a deadline of months.
IMPOSSIBLE_SIZES = {'twenty-nines': '9' * 20, 'four-hundred-nines': '9' * 400, 'over-5-tib': str(5 * 2 ** 40 + 1),
                    'negative': '-5'}


@pytest.mark.parametrize('shape', sorted(IMPOSSIBLE_SIZES))
def test_an_impossible_declared_size_is_refused_before_download(gcs, monkeypatch, shape):
    monkeypatch.setattr(sources, 'SOURCE_MIN_BYTES_PER_SECOND', 256 * 1024)   # the real rate
    server = gcs('control', size=IMPOSSIBLE_SIZES[shape])
    thread, outcome = in_thread(fetch)
    thread.join(3)
    ok = bool(not thread.is_alive())
    assert ok, 'diagnostic check failed: tests/test_source_fetch_deadline.py:impossible-size-ended'
    raised = outcome.get('raised')
    ok = bool(isinstance(raised, SourceError) and 'impossible size' in str(raised))
    assert ok, 'diagnostic check failed: tests/test_source_fetch_deadline.py:impossible-size-refused'
    ok = bool(server.media == 0)
    assert ok, 'diagnostic check failed: tests/test_source_fetch_deadline.py:impossible-size-no-media'


@pytest.mark.parametrize('size', ['20', 'not-a-size'])
def test_control_a_plausible_or_unparseable_size_still_fetches(gcs, size):
    server = gcs('control', size=size)
    thread, outcome = in_thread(fetch)
    thread.join(DEADLINE + SLACK)
    ok = bool(not thread.is_alive() and outcome.get('value') == BODY and server.media == 1)
    assert ok, 'diagnostic check failed: tests/test_source_fetch_deadline.py:plausible-size-fetched'


def test_a_download_deadline_has_a_ceiling(monkeypatch):
    monkeypatch.setattr(sources, 'SOURCE_MIN_BYTES_PER_SECOND', 256 * 1024)
    ok = bool(sources.download_seconds(str(5 * 2 ** 40)) <= 6 * 3600)
    assert ok, 'diagnostic check failed: tests/test_source_fetch_deadline.py:deadline-ceiling'
