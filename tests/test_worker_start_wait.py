"""`apu worker start` waits until its worker runs or has ended. A worker that ends at once has written its last
record before it ended: the starter must read that record, not report "did not become running"."""
from types import SimpleNamespace

import pytest

from apu import workers
from apuq.cli.out import CliError

FINAL = {'pid': 900000011, 'state': 'failed', 'exit_code': 6}


def model(monkeypatch, records, running=False):
    """A worker that ends right after the starter has read its first record; the later reads give the last one."""
    seen = []

    def read(queue, identity):
        seen.append(1)
        return records[min(len(seen), len(records)) - 1]
    monkeypatch.setattr(workers.local, 'read_presence', read)
    monkeypatch.setattr(workers.local, 'worker_running', lambda queue, identity: running)
    monkeypatch.setattr(workers, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda seconds: None))
    return SimpleNamespace(pid=FINAL['pid'], poll=lambda: 6 if seen else None)


@pytest.mark.parametrize('first', [None, {'pid': FINAL['pid'], 'state': 'starting', 'exit_code': None},
                                   {'pid': FINAL['pid'], 'state': 'running', 'exit_code': None}])
def test_a_worker_that_ends_after_the_look_is_read_once_more(monkeypatch, first):
    workers._wait_started('stocks', 'stocks-w1', model(monkeypatch, [first, FINAL]))


@pytest.mark.parametrize('left', [None, {'pid': FINAL['pid'], 'state': 'running', 'exit_code': None},
                                  dict(FINAL, pid=900000012)])
def test_a_worker_that_ended_without_a_last_record_is_refused(monkeypatch, left):
    with pytest.raises(CliError, match='did not become running'):
        workers._wait_started('stocks', 'stocks-w1', model(monkeypatch, [left]))


def test_a_running_worker_is_enough(monkeypatch):
    record = {'pid': FINAL['pid'], 'state': 'running', 'exit_code': None}
    workers._wait_started('stocks', 'stocks-w1', model(monkeypatch, [record], running=True))
