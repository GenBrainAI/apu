"""A gs:// fetch never sends its bearer token to another origin (task-e74ea9d6).

sources.py added ``Authorization: Bearer`` with add_header and let urllib follow redirects. urllib's redirect handler
copies ordinary headers to the new URL, so a 30x from the bucket endpoint to another host handed that host the token.
Real sockets on 127.0.0.1, no model: server A answers 302 and server B, on another port, records what it receives.
"""
import json
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import apu.sources as sources
from apu.sources import GcsSource, SourceError

TOKEN = 'redirect-test-token'
BODY = b'0123456789abcdefghij'


def start(redirect_to):
    """A fake GCS endpoint. ``redirect_to(server, path)`` gives a Location for the request, or None to answer it."""
    state = {'auth_seen': 0, 'requests': 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state['requests'] += 1
            if self.headers.get('Authorization') is not None:
                state['auth_seen'] += 1
            where = redirect_to(server, self.path)
            if where is not None:
                self.send_response(302)
                self.send_header('Location', where)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if 'alt=media' in self.path:
                reply, kind = BODY, 'application/octet-stream'
            else:
                reply = json.dumps({'name': 'obj', 'generation': '1', 'size': str(len(BODY))}).encode()
                kind = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.state = state
    server.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def servers(monkeypatch):
    started = []
    monkeypatch.setattr(sources, 'ambient_token', lambda: (TOKEN, 'the test'))

    def make(redirect_to):
        server = start(redirect_to)
        started.append(server)
        return server
    yield make
    for server in started:
        server.shutdown()
        server.server_close()


def fetch():
    item, = list(GcsSource('gs://bucket/obj').items())
    with item.open() as stream:
        return stream.read()


def test_cross_origin_redirect_never_carries_the_bearer(servers, monkeypatch):
    other = servers(lambda server, path: None)
    first = servers(lambda server, path: f'http://127.0.0.1:{other.port}{path}')
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{first.port}')
    try:
        fetch()
    except SourceError:
        pass   # refusing the redirect is allowed; leaking the token is not
    leaked = other.state['auth_seen']
    diagnostic_ok = bool(leaked == 0)
    assert diagnostic_ok, 'the other origin received the bearer token'
    diagnostic_ok = bool(first.state['auth_seen'] >= 1)
    assert diagnostic_ok, 'the original origin did not receive the bearer token'


def test_cross_origin_redirect_is_refused(servers, monkeypatch):
    other = servers(lambda server, path: None)
    first = servers(lambda server, path: f'http://127.0.0.1:{other.port}{path}')
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{first.port}')
    with pytest.raises(SourceError):
        fetch()
    diagnostic_ok = bool(other.state['requests'] == 0)
    assert diagnostic_ok, 'a cross-origin redirect was followed'


def test_same_origin_redirect_still_authenticates(servers, monkeypatch):
    def hop_once(server, path):
        if 'hopped=1' in path:
            return None
        return f'http://127.0.0.1:{server.port}{path}{"&" if "?" in path else "?"}hopped=1'
    origin = servers(hop_once)
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{origin.port}')
    got = fetch()
    diagnostic_ok = bool(got == BODY)
    assert diagnostic_ok, 'a same-origin redirected fetch did not return the object'
    # every request, the redirected ones included, carried the token: 2 requests per hop pair, 2 hops
    diagnostic_ok = bool(origin.state['requests'] >= 4 and origin.state['auth_seen'] == origin.state['requests'])
    assert diagnostic_ok, 'a same-origin redirect lost the bearer token'


def _hop_then(target):
    def hop(a, b, path):
        if 'hopped=1' in path:
            return target(a, b, path)
        return f'http://127.0.0.1:{a.port}{path}{"&" if "?" in path else "?"}hopped=1'
    return hop


# NIT sweep item 3 (secrev spec ea788f25): every shape below is refused as cross-origin with the named SourceError,
# never a ValueError traceback; A answers only the requests listed, and B none. The first five were refused already.
REFUSED_REDIRECTS = {
    'cross-origin': (lambda a, b, path: f'http://127.0.0.1:{b.port}{path}', 1),
    'userinfo-other-host': (lambda a, b, path: f'http://u:p@127.0.0.1:{b.port}{path}', 1),
    'scheme-relative': (lambda a, b, path: f'//127.0.0.1:{b.port}{path}', 1),
    'same-origin-then-cross': (_hop_then(lambda a, b, path: f'http://127.0.0.1:{b.port}{path}'), 2),
    'localhost-alias': (lambda a, b, path: f'http://localhost:{a.port}{path}', 1),
    'userinfo-same-host': (lambda a, b, path: f'http://u:p@127.0.0.1:{a.port}{path}', 1),
    'port-out-of-range': (lambda a, b, path: f'http://127.0.0.1:99999{path}', 1),
    'port-not-a-number': (lambda a, b, path: f'http://127.0.0.1:abc{path}', 1),
    # task-83daf6f7 (secrev rulings 948e725d / 80ddfe8c): an EMPTY userinfo was read as no userinfo, and a Location
    # urllib cannot parse raised its ValueError before the origin check ran.
    'empty-userinfo': (lambda a, b, path: f'http://@127.0.0.1:{a.port}{path}', 1),
    'empty-user-and-password': (lambda a, b, path: f'http://:@127.0.0.1:{a.port}{path}', 1),
    'unparseable-ipv6': (lambda a, b, path: f'http://[::1{path}', 1),
}


@pytest.mark.parametrize('shape', sorted(REFUSED_REDIRECTS))
def test_a_redirect_shape_off_the_origin_is_refused_by_name(servers, monkeypatch, shape):
    where, a_requests = REFUSED_REDIRECTS[shape]
    other = servers(lambda server, path: None)
    first = servers(lambda server, path: where(server, other, path))
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{first.port}')
    raised = None
    try:
        fetch()
    except Exception as exc:   # noqa: BLE001 - the test reads the type and the constant reason
        raised = exc
    diagnostic_ok = bool(isinstance(raised, SourceError) and 'another origin' in str(raised))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:refused-by-name'
    diagnostic_ok = bool(first.state['requests'] == a_requests and other.state['requests'] == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:no-extra-request'
    shown = ''.join(traceback.format_exception(raised)) + repr(raised) if raised is not None else ''
    diagnostic_ok = bool(TOKEN not in shown)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:token-in-exception'


def test_same_origin_redirect_with_an_at_sign_in_the_path_still_works(servers, monkeypatch):
    # control for task-83daf6f7: only an '@' in the AUTHORITY is refused; one in the path or query is ordinary
    def hop_once(server, path):
        if 'hopped=1' in path:
            return None
        return f'http://127.0.0.1:{server.port}/at@sign{path}{"&" if "?" in path else "?"}hopped=1&q=a@b'
    origin = servers(hop_once)
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{origin.port}')
    got = fetch()
    diagnostic_ok = bool(got == BODY)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:at-in-path'
    diagnostic_ok = bool(origin.state['requests'] >= 4 and origin.state['auth_seen'] == origin.state['requests'])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:at-in-path-auth'


class _NextHopFailure(ValueError):
    """Raised while opening a same-origin next hop; it is not a statement about the Location."""


def _chain(exc):
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ if exc.__cause__ is not None else (None if exc.__suppress_context__ else exc.__context__)
    return seen


def test_a_value_error_opening_a_same_origin_hop_is_a_fixed_source_error(servers, monkeypatch):
    # #128 NIT (ceo seq 17707): only parsing the Location may become the cross-origin refusal.
    # ceo seq 17710: any other ValueError from the opener is a fixed, value-free SourceError; no raw ValueError leaves _request.
    def hop_once(server, path):
        if 'hopped=1' in path:
            return None
        return f'http://127.0.0.1:{server.port}{path}{"&" if "?" in path else "?"}hopped=1'
    origin = servers(hop_once)
    monkeypatch.setenv('STORAGE_EMULATOR_HOST', f'http://127.0.0.1:{origin.port}')
    original = sources._DeadlineHTTPHandler.http_open
    def http_open(self, req):
        if 'hopped=1' in req.full_url:
            raise _NextHopFailure(f'next hop failed with {TOKEN}')   # a value that must not reach the user
        return original(self, req)
    monkeypatch.setattr(sources._DeadlineHTTPHandler, 'http_open', http_open)
    raised = None
    try:
        fetch()
    except Exception as exc:   # noqa: BLE001 - the test reads the type and text
        raised = exc
    diagnostic_ok = bool(isinstance(raised, SourceError))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:next-hop-source-error'
    diagnostic_ok = bool(str(raised) == 'gs://bucket/obj: bucket request failed')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:next-hop-fixed-text'
    diagnostic_ok = bool('another origin' not in str(raised))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:next-hop-not-cross-origin'
    diagnostic_ok = bool(not any(TOKEN in str(e) or TOKEN in repr(e) for e in _chain(raised)))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:next-hop-token-free'
    diagnostic_ok = bool(origin.state['requests'] == 1)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_source_redirect_bearer.py:next-hop-requests'
