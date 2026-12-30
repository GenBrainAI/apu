"""Cache fallback behavior with POSIX open capabilities removed."""
import hashlib
import io
import json
import os
import stat
from types import SimpleNamespace

import pytest

from apu import cache as m


@pytest.fixture
def portable_cache(tmp_path, monkeypatch):
    c = m.Cache(tmp_path)
    digest, _ = c.put_stream(io.BytesIO(b'normal'))
    c.record_key('remote-key', digest)
    monkeypatch.delattr(os, 'O_NOFOLLOW', raising=False)
    monkeypatch.delattr(os, 'O_NONBLOCK', raising=False)
    # The lstat/open/fstat fallback is the Windows path only (#127 NIT): run these as that platform.
    monkeypatch.setattr(m, '_WINDOWS', True, raising=False)
    return c, digest


def test_portable_key_hit(portable_cache):
    c, digest = portable_cache
    assert c.lookup_key('remote-key') == digest


def test_portable_key_miss(portable_cache):
    c, _ = portable_cache
    assert c.lookup_key('missing') is None


def test_portable_manifest(portable_cache):
    c, _ = portable_cache
    c.write_manifest('demo', [])
    path = c.work / 'demo' / '.apu-files.json'
    before = path.stat().st_ino
    c.write_manifest('demo', [])
    assert path.stat().st_ino == before
    assert json.loads(path.read_text()) == {'files': []}


def test_portable_content(portable_cache):
    c, digest = portable_cache
    assert m._same_content(c.blob_path(digest), digest)
    assert not m._same_content(c.blob_path(digest), hashlib.sha256(b'other').hexdigest())


@pytest.mark.parametrize('kind', ['symlink', 'reparse', 'directory'])
def test_portable_refuses_before_open(portable_cache, monkeypatch, kind):
    c, _ = portable_cache
    path = c._key_path('remote-key')
    info = path.lstat()
    mode = {'symlink': stat.S_IFLNK, 'directory': stat.S_IFDIR}.get(kind, info.st_mode)
    original_lstat = os.lstat
    def lstat(value, *args, **kwargs):
        if value == path:
            return SimpleNamespace(st_mode=mode, st_dev=info.st_dev, st_ino=info.st_ino,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if kind == 'reparse' else 0)
        return original_lstat(value, *args, **kwargs)
    def forbidden_open(*args, **kwargs):
        pytest.fail('unsafe leaf reached open', pytrace=False)
    monkeypatch.setattr(os, 'lstat', lstat)
    monkeypatch.setattr(os, 'open', forbidden_open)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')


@pytest.mark.parametrize('changed', ['st_dev', 'st_ino', 'st_mode'])
def test_portable_checks_open_descriptor(portable_cache, monkeypatch, changed):
    c, _ = portable_cache
    original_fstat = os.fstat
    descriptors = []
    def fstat(fd):
        info = original_fstat(fd)
        descriptors.append(fd)
        values = {name: getattr(info, name) for name in ('st_dev', 'st_ino', 'st_mode', 'st_size')}
        values[changed] = stat.S_IFDIR if changed == 'st_mode' else values[changed] + 1
        return SimpleNamespace(**values)
    monkeypatch.setattr(os, 'fstat', fstat)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        original_fstat(descriptors[0])


def test_portable_byte_limit(portable_cache):
    c, _ = portable_cache
    c._key_path('remote-key').write_bytes(b' ' * (m.KEY_MAX_BYTES + 1))
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')


def test_nested_json_is_miss(tmp_path):
    c = m.Cache(tmp_path)
    c.keys.mkdir()
    c._key_path('remote-key').write_text('[' * 2000 + '0' + ']' * 2000)
    assert c.lookup_key('remote-key') is None


def test_portable_inode_replaced_at_open(portable_cache, monkeypatch):
    c, digest = portable_cache
    path = c._key_path('remote-key')
    replacement = c.root / 'replacement'
    replacement.write_bytes(path.read_bytes())
    original_open = os.open
    def opened(value, *args, **kwargs):
        if value == path:
            os.replace(replacement, path)
        return original_open(value, *args, **kwargs)
    monkeypatch.setattr(os, 'open', opened)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')
    monkeypatch.setattr(os, 'open', original_open)
    assert c.lookup_key('remote-key') == digest


# --- #127 NITs (ceo seq 17707) ---------------------------------------------------

@pytest.mark.parametrize('missing', ['both-flags', 'no-follow-only'])
def test_posix_without_open_flags_refuses_before_open(portable_cache, monkeypatch, missing):
    # On POSIX the lstat-then-open fallback leaves a window in which a FIFO swapped in can hang the open.
    c, _ = portable_cache
    monkeypatch.setattr(m, '_WINDOWS', False, raising=False)
    if missing == 'no-follow-only':
        monkeypatch.setattr(os, 'O_NONBLOCK', 0o4000, raising=False)
    def forbidden_open(*args, **kwargs):
        pytest.fail('POSIX fallback reached open', pytrace=False)
    monkeypatch.setattr(os, 'open', forbidden_open)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')


def test_posix_without_non_block_still_refuses(portable_cache, monkeypatch):
    # control: a POSIX system with O_NOFOLLOW but no O_NONBLOCK was refused before #127 and still is
    c, _ = portable_cache
    monkeypatch.setattr(m, '_WINDOWS', False, raising=False)
    monkeypatch.setattr(os, 'O_NOFOLLOW', 0o400000, raising=False)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')


def _zero_inode(monkeypatch, path, changed=None):
    """lstat and fstat both report st_ino 0 (identity unknown); ``changed`` alters one field on the descriptor."""
    original_lstat, original_fstat = os.lstat, os.fstat
    def fields(info):
        return {name: getattr(info, name) for name in ('st_mode', 'st_dev', 'st_size', 'st_mtime_ns')}
    def lstat(value, *args, **kwargs):
        info = original_lstat(value, *args, **kwargs)
        if value != path:
            return info
        return SimpleNamespace(st_ino=0, st_file_attributes=0, **fields(info))
    def fstat(fd):
        values = fields(original_fstat(fd))
        if changed is not None:
            values[changed] += 1
        return SimpleNamespace(st_ino=0, **values)
    monkeypatch.setattr(os, 'lstat', lstat)
    monkeypatch.setattr(os, 'fstat', fstat)


@pytest.mark.parametrize('changed', ['st_dev', 'st_size', 'st_mtime_ns'])
def test_unknown_inode_compares_device_size_and_mtime(portable_cache, monkeypatch, changed):
    c, _ = portable_cache
    _zero_inode(monkeypatch, c._key_path('remote-key'), changed)
    with pytest.raises(m.FetchError, match='cache key:'):
        c.lookup_key('remote-key')


def test_unknown_inode_same_file_still_hits(portable_cache, monkeypatch):
    # control: st_ino 0 on both stats with the same device, size and mtime is the same file
    c, digest = portable_cache
    _zero_inode(monkeypatch, c._key_path('remote-key'))
    assert c.lookup_key('remote-key') == digest
