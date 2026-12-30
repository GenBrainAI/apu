"""E1-E4: real reader refusals, bounded children for planted FIFOs and swaps."""
import sys
import unittest

if sys.platform == 'win32':
    raise unittest.SkipTest('POSIX store probes require FIFOs and no-follow opens')

import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from apu.cache import Cache, FetchError
from apu import cli

PROBE = '''
import builtins, hashlib, io, os, sys
from pathlib import Path
from apu import cache as m
from apu.sources import Item
root, mode = Path(sys.argv[1]), sys.argv[2]
c = m.Cache(root)
if mode.startswith('same-'):
    target = root / 'dest'
    target.write_bytes(b'normal')
    outside = root / 'outside'
    outside.write_bytes(b'normal')
    original_open, original_os_open = builtins.open, os.open
    swapped = False
    def swap(path):
        global swapped
        if not swapped and Path(path) == target:
            swapped = True
            target.unlink()
            if mode == 'same-fifo':
                os.mkfifo(target)
            else:
                target.symlink_to(outside)
    def opened(path, *args, **kwargs):
        swap(path)
        return original_open(path, *args, **kwargs)
    def os_opened(path, *args, **kwargs):
        swap(path)
        return original_os_open(path, *args, **kwargs)
    builtins.open, os.open = opened, os_opened
    result = m._same_content(target, hashlib.sha256(b'normal').hexdigest())
    print('different' if not result else 'same')
else:
    class Source:
        def items(self):
            yield Item('', lambda: io.BytesIO(b'normal'), key='remote-key', label='remote')
    m.open_source = lambda *args: Source()
    try:
        result = m.fetch({'name':'demo', 'repos':[], 'files':[{'src':'gs://bucket/x', 'dest':'x'}]}, root, root)
        print('ok')
    except m.FetchError as exc:
        print('refused ' + str(exc))
'''


def probe(root, mode):
    try:
        done = subprocess.run([sys.executable, '-c', PROBE, str(root), mode],  # launch: owned Python reader probe
                              capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        pytest.fail('store reader blocked past the three-second bound', pytrace=False)
    diagnostic_ok = bool(done.returncode == 0 and 'Traceback' not in done.stderr)
    assert diagnostic_ok, 'reader probe must return without a traceback'
    return done.stdout.strip()


def key_record(tmp_path):
    c = Cache(tmp_path)
    c.keys.mkdir(parents=True)
    c.blobs.mkdir(parents=True)
    digest = hashlib.sha256(b'normal').hexdigest()
    c.blob_path(digest).write_bytes(b'normal')
    return c, c._key_path('remote-key'), json.dumps({'key': 'remote-key', 'sha256': digest})


@pytest.mark.parametrize('kind', ['fifo', 'symlink', 'oversized'])
def test_fetch_refuses_unsafe_key(tmp_path, kind):
    c, path, body = key_record(tmp_path)
    if kind == 'fifo':
        os.mkfifo(path)
    elif kind == 'symlink':
        outside = tmp_path / 'outside'
        outside.write_text(body)
        path.symlink_to(outside)
    else:
        path.write_text(body + ' ' * (1024 * 1024))
    result = probe(tmp_path, 'fetch')
    diagnostic_ok = bool(result.startswith('refused cache key:'))
    assert diagnostic_ok, 'fetch must name and refuse the unsafe cache key'


def test_fetch_regular_key_and_missing_key_work(tmp_path):
    c, path, body = key_record(tmp_path)
    path.write_text(body)
    assert probe(tmp_path, 'fetch') == 'ok'
    path.unlink()
    assert probe(tmp_path, 'fetch') == 'ok'
    assert c.lookup_key('remote-key') == hashlib.sha256(b'normal').hexdigest()


@pytest.mark.parametrize('kind', ['symlink', 'fifo', 'oversized'])
def test_manifest_refuses_unsafe_record(tmp_path, kind):
    c = Cache(tmp_path)
    path = c.work / 'demo' / '.apu-files.json'
    path.parent.mkdir(parents=True)
    if kind == 'symlink':
        outside = tmp_path / 'outside'
        outside.write_text('{"files": []}\n')
        path.symlink_to(outside)
    elif kind == 'fifo':
        os.mkfifo(path)
    else:
        path.write_bytes(b' ' * (4 * 1024 * 1024 + 1))
    with pytest.raises(FetchError, match='manifest:'):
        c.write_manifest('demo', [])


def test_manifest_missing_and_regular_control(tmp_path):
    c = Cache(tmp_path)
    c.write_manifest('demo', [])
    path = c.work / 'demo' / '.apu-files.json'
    before = path.stat().st_ino
    c.write_manifest('demo', [])
    assert path.stat().st_ino == before
    assert json.loads(path.read_text()) == {'files': []}


@pytest.mark.parametrize('mode', ['same-fifo', 'same-link'])
def test_content_swap_is_not_read(tmp_path, mode):
    assert probe(tmp_path, mode) == 'different'


@pytest.mark.parametrize('kind', ['fifo', 'corrupt', 'directory'])
def test_registry_cli_refuses_unreadable_database(apu_home, capsys, kind):
    apu_home.mkdir()
    path = apu_home / 'registry.db'
    if kind == 'fifo':
        os.mkfifo(path)
    elif kind == 'directory':
        path.mkdir()
    else:
        path.write_bytes(b'not a sqlite database')
    assert cli.main(['list', '--as', 'owner']) == 1
    diagnostic_ok = bool('registry.db:' in capsys.readouterr().err)
    assert diagnostic_ok, 'CLI must name the unreadable registry'


def test_registry_empty_control(capsys):
    assert cli.main(['list', '--as', 'owner']) == 0
    diagnostic_ok = bool(capsys.readouterr().err == '')
    assert diagnostic_ok, 'empty healthy registry must not report a refusal'


@pytest.mark.parametrize('body', ['null', '[]', '{"key":"remote-key","sha256":[]}',
                                  '{"key":"remote-key","sha256":"../../outside"}', 'invalid'])
def test_bad_key_shapes_are_cache_misses(tmp_path, body):
    c, path, _ = key_record(tmp_path)
    path.write_text(body)
    assert c.lookup_key('remote-key') is None


def test_record_growth_is_bounded_and_descriptor_closed(tmp_path, monkeypatch):
    from apu import cache as m
    path = tmp_path / 'record'
    path.write_bytes(b'x' * 33)
    real_fstat = os.fstat
    descriptors = []
    def report_smaller(fd):
        info = real_fstat(fd)
        descriptors.append(fd)
        from types import SimpleNamespace
        return SimpleNamespace(st_mode=info.st_mode, st_size=0)
    monkeypatch.setattr(os, 'fstat', report_smaller)
    with pytest.raises(OSError, match='size limit'):
        m._read_record(path, 32)
    for fd in descriptors:
        with pytest.raises(OSError):
            real_fstat(fd)


def test_content_growth_stops_at_initial_size(tmp_path, monkeypatch):
    from apu import cache as m
    from types import SimpleNamespace
    path = tmp_path / 'content'
    path.write_bytes(b'normal')
    real_fstat = os.fstat
    def report_smaller(fd):
        info = real_fstat(fd)
        return SimpleNamespace(st_mode=info.st_mode, st_size=1)
    monkeypatch.setattr(os, 'fstat', report_smaller)
    assert not m._same_content(path, hashlib.sha256(b'normal').hexdigest())


def test_nonblocking_capability_missing_refuses_before_open(tmp_path, monkeypatch):
    from apu import cache as m
    path = tmp_path / 'record'
    path.write_text('regular')
    monkeypatch.delattr(os, 'O_NONBLOCK')
    with pytest.raises(OSError, match='unavailable'):
        m._read_record(path, 32)


def test_registry_query_error_is_named(tmp_path):
    from apu.registry import Registry, RegistryError
    reg = Registry(tmp_path / 'registry.db')
    with reg._conn() as conn:
        conn.execute('DROP TABLE agents')
    with pytest.raises(RegistryError, match='registry.db:'):
        reg.agent('demo')


def test_named_list_does_not_hide_storage_errors(tmp_path, monkeypatch, capsys):
    from apu import registry
    reg = registry.Registry(tmp_path / 'registry.db')
    with reg._conn() as conn:
        conn.execute('DROP TABLE agents')
    monkeypatch.setattr(registry, 'Registry', lambda: reg)
    assert cli.main(['list', 'demo', '--as', 'owner']) == 1
    diagnostic_ok = bool('registry.db:' in capsys.readouterr().err)
    assert diagnostic_ok, 'a query failure must not be mistaken for a missing grant'
