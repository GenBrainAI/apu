"""E5 bounds bytes without rejecting user-named symlinks or pipe descriptors."""
import os
from pathlib import Path

import pytest

from apu.work import QueueClient, WorkError

URL = 'http://localhost/queues/demo'


def test_oversized_single_line_token_is_refused(tmp_path):
    path = tmp_path / 'credential'
    path.write_bytes(b'x' * (10 * 1024 * 1024))
    with pytest.raises(WorkError, match='--token-file:'):
        QueueClient(URL, str(path))


def test_token_byte_boundary(tmp_path):
    path = tmp_path / 'credential'
    path.write_bytes(b'x' * 65536)
    assert len(QueueClient(URL, str(path))._token) == 65536
    path.write_bytes(b'x' * 65537)
    with pytest.raises(WorkError, match='--token-file:'):
        QueueClient(URL, str(path))


@pytest.mark.skipif(os.name == 'nt', reason='symlink privilege differs on Windows')
def test_symlinked_token_keeps_working(tmp_path):
    path = tmp_path / 'credential'
    path.write_text('synthetic-test-credential\n')
    link = tmp_path / 'mounted-secret'
    link.symlink_to(path)
    assert len(QueueClient(URL, str(link))._token) == 25


@pytest.mark.skipif(not Path('/dev/fd').is_dir(), reason='requires /dev/fd pipe descriptors')
def test_pipe_token_keeps_working():
    rd, wr = os.pipe()
    try:
        os.write(wr, b'synthetic-test-credential\n')
    finally:
        os.close(wr)
    try:
        assert len(QueueClient(URL, f'/dev/fd/{rd}')._token) == 25
    finally:
        os.close(rd)
